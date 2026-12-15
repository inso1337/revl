"""revl -> cordis-go backend.

Emits idiomatic Go targeting **github.com/0xdenny218/stc-go** (pinned in
backends/go/scenarios/go.mod) — a Go implementation of the same
spatiotemporal-composability paradigm revl compiles for. `emit(ir) -> str`
produces one Go source file (package `emitted`).

Backend contract (DESIGN.md §7), mapped to stc-go:

  | revl                    | Go (stc-go)                                            |
  |-------------------------|--------------------------------------------------------|
  | service                 | `type <Name> interface { <M>(…) … }`                   |
  | component               | `func <Name>(cfg) stc.Component` (Apply closure)       |
  | requires k: S           | `Inject: []stc.Key{_key_k}` + `stc.Service[S](ctx, …)` |
  | provides k: S           | `impl <Comp>_<k>` + `ctx.Provide(_key_k, S(impl))`     |
  | effect E undo U         | `ctx.Effect(func() stc.Inverse { E; return func()…U })`|
  | isolate k in realm("R") | load-site `ctx.Isolate(_key_k, _revlRealm("R"))`       |
  | emit                    | plain method call                                      |
  | format                  | `fmt.Sprintf(…)`                                        |

Realm placement is applied to the load-target context (the emitted
`Load<Name>` helper), NOT inside the Apply body — isolating inside Apply runs
after stc-go's Inject gate has already evaluated on the un-isolated context,
which strands a realm-scoped consumer in Pending forever. This mirrors the
same fix carried in the Rust backend (`_revl_realm`).

Scope: ir_version 1, 2 and 3. Components (effect/inverse, config+defaults,
provide/inject, provide-method bodies, isolate, intercept), v3 pure functions
and the typed core (`_go_v3_expr`, `_emit_v3_go_types`, the `backends/go/v3`
stdlib), and instance-parametric `spawn` (`_spawn_expr`, one `*stc.Realm` per
spawn, scenario `backends/go/scenarios/spawn.rvl`).
"""

from __future__ import annotations

import json
import math
import re
import sys
from typing import Optional


class EmitError(ValueError):
    pass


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


# Dispatcher conformance (roadmap item 76a). This file carries TWO expression
# dispatchers — `_expr` (component/method bodies, the stc-go live world) and
# `_go_v3_expr` (pure fn bodies) — and the sets below declare, as data, the IR
# expression kinds each one must render, plus the kinds each one deliberately
# refuses with a named tier-limit EmitError (never the "unsupported expr
# kind" fall-through). tests/test_expr_dispatcher_conformance.py checks them
# against the frontend schema (src/revl/lower.py: EXPR_KINDS /
# EXPR_KINDS_FN / EXPR_KINDS_COMPONENT).
#
# Component-position refusals are real v1/v2 limits of the stc-go world: an
# anonymous record literal has no declared record type to render (declaring
# one moves the document to the v3 combined path, where the record type and
# the live component are rendered together (issue #1321)), match/arrow/`?.`
# have no lowering there yet, and an Opt/Result construction in a true VALUE
# position (bound to a local, passed as an argument) is refused by the tier's
# tuple-Opt design — return position lowers, including inside a ternary, which
# `_emit_return` spreads into an `if` statement (issue #1376). Each refusal
# names the limit and a workaround. `hole` is refused at the document level by
# the pre-emit walk.
EXPR_DISPATCHERS: dict[str, frozenset[str]] = {
    "component": frozenset({
        "bin", "builtin", "call", "config", "field", "fn", "format",
        "host", "if", "index", "instance-get", "list", "lit", "maplit",
        "name", "req", "spawn", "un", "var",
    }),
    "fn": frozenset({
        "adt", "arrow", "bin", "builtin", "call", "field", "if", "index",
        "interp", "len", "list", "lit", "maplit", "match", "name", "optcall",
        "optfield", "record", "record_update", "un", "var",
    }),
}
EXPR_REFUSED: dict[str, frozenset[str]] = {
    # kinds the component dispatcher deliberately refuses (named tier limits)
    "component": frozenset({
        "adt",        # bare Opt/Result construction outside return position
        "arrow",      # arrow values have no lowering in the stc-go world yet
        "match",      # no match lowering in the stc-go world yet
        "optcall",    # `?.` has no lowering in the stc-go world yet
        "optfield",   # `?.` has no lowering in the stc-go world yet
        "record",     # needs a declared record type the v1/v2 tier carries none of
        "record_update",  # the copy needs that same declared struct type
    }),
    # kinds the fn dispatcher deliberately refuses
    "fn": frozenset(),
}
# kinds refused at the document level on every position
EXPR_REFUSED_DOCUMENT: frozenset[str] = frozenset({"hole"})


# --------------------------------------------------------------------------
# identifiers / types
# --------------------------------------------------------------------------

# -- namespaced provision keys (issue #1914, docs/namespacing.md) ------------
#
# A provision key may be QUALIFIED (`acme::greeter`). The qualified string is
# the wiring identity the *compiler* compares (G2 conflict checks, injection
# resolution, `revl audit`) and every tier keeps it in the IR (and in the
# emitted `stc.NewKey[T]("<qualified>")` value, so two realms still agree on
# it); a host identifier cannot contain `:`, so every site that turns a key
# into a Go identifier goes through `_host_key`.
#
#   _host_key(k) = k                                       if k is unqualified
#                = "__".join(_esc(p) for p in k.split("::"))   otherwise
#   _esc(p)      = p.replace("_", "_u")
#
# so `acme::greeter` mangles to `acme__greeter` (docs/namespacing.md).
# INJECTIVITY, in three steps:
#  1. `_esc` is injective: every `_` in its image is followed by the `u` it was
#     emitted with, so decoding is forced (`_u` -> `_`, everything else
#     literal) and two distinct parts cannot share a spelling.
#  2. `_esc(p)` never ends in `_` (every `_` is paired) and never contains
#     `__`, so splitting the joined form on `__` recovers the part list
#     exactly. 1 + 2 => `_host_key` is injective ON QUALIFIED KEYS: `a::b__c`
#     and `a__b::c` stay distinct (`a__b_u_uc` vs `a_u_ub__c`).
#  3. An unqualified key is returned unchanged and a qualified key's image
#     ALWAYS contains `__`, so an unqualified key can only be captured by a
#     qualified one when it already spells a mangled qualified key (`a__b`
#     beside `a::b`). That single residual is refused loudly by
#     `_check_host_keys` instead of being silently aliased.
KEY_NAMESPACE_SEP = "::"


def _host_key(key):
    """Mangle a qualified provision key into a host identifier; an unqualified
    key is returned unchanged, so a document that uses no namespacing emits
    byte-for-byte what it emitted before."""
    if not isinstance(key, str) or KEY_NAMESPACE_SEP not in key:
        return key
    return "__".join(part.replace("_", "_u") for part in key.split(KEY_NAMESPACE_SEP))


def _key_binding(key: str) -> str:
    """The local binding a qualified key introduces: its trailing segment
    (`acme::greeter` -> `greeter`), which is what an IR `req` node and the
    isolate/intercept/route tables carry (mirrors `src/revl/lower.py`)."""
    return key.rsplit(KEY_NAMESPACE_SEP, 1)[-1]


def _key_ident(key) -> str:
    """The identifier fragment a provision key contributes to a Go name. One
    helper for every such site (the router struct and ctor, the provide-impl
    struct and its value, the key var) so they cannot disagree, and so the
    collision check below sees exactly the identifiers that get emitted."""
    return _camel(_host_key(key))


def _check_host_keys(ir) -> None:
    """Refuse the residual collisions a mangled key cannot escape. Go's own
    `_camel` collapses `_`, so the comparison is on the IDENTIFIER a key emits
    (`_keyAcmeGreeter` for both `acme::greeter` and the flat `acme_greeter`),
    not on `_host_key(k)`: two distinct keys landing on one identifier would
    otherwise be a duplicate `var` or a duplicate type, never a silent
    aliasing. Empty (and so a no-op) for every document that uses neither
    namespacing nor a doubly-underscored key."""
    seen: dict = {}
    for comp in ir.get("components") or []:
        for table in ("provides", "requires", "routes", "isolate", "intercept"):
            for key in (comp.get(table) or {}):
                ident = _key_ident(key)
                first = seen.setdefault(ident, key)
                if first != key:
                    raise EmitError(
                        "provision keys %r and %r both mangle to the Go "
                        "identifier %r: rename one of them (Go identifiers "
                        "drop '_', so a key containing '__' collides with a "
                        "namespaced key's mangled spelling)"
                        % (first, key, ident))


def _camel(name: str) -> str:
    """snake_or_lower -> UpperCamel (exported Go identifier)."""
    parts = str(name).replace("-", "_").split("_")
    return "".join(p[:1].upper() + p[1:] for p in parts if p)


def _lower_camel(name: str) -> str:
    c = _camel(name)
    return c[:1].lower() + c[1:] if c else c


def _key_var(name: str) -> str:
    return "_key" + _key_ident(name)


def _realm_helper_name() -> str:
    return "_revlRealm"


_PRIM = {
    "Str": "string",
    "Int": "int",
    "Int32": "int32",
    "Float": "float64",
    "Bool": "bool",
    "Unit": "",
}

# When rendering an ir_version-3 document that contains a component, the
# integer width converges with the pure v3 tier (int64) so the shared stdlib
# preamble (revlListLen &c., which return int64) type-checks against emitted
# method bodies. ir_version 1/2 keep `int`, byte-for-byte with the frozen
# scenarios. Set per emit() call; never read outside a single call.
_V3_MODE = False


def _go_widen_int(expr: str) -> str:
    """A revl `Int` expression as a Go int64, for strconv.FormatInt (item 434 (f)).

    The pure v3 tier already lowers `Int` to int64; the ir_version 1/2
    component tier lowers it to `int`, which FormatInt does not accept.
    """
    return expr if _V3_MODE else "int64(%s)" % expr

# The declared record/variant types of the current document (ir["types"]),
# for the component/method renderer: record literals need the struct name for
# their field set, and ADT construction/match need the case -> (adt, payload)
# layout. Only meaningful under _V3_MODE; empty for v1/v2.
_V3_TYPES: dict = {}

# The document's v3 typed-core types (records/ADTs) are materialized as Go
# structs/sealed interfaces in THIS package, so a component/provide-method body
# lowers record literals, field access, ADT construction and `match` against
# them. True on two paths:
#   * emit_placement's typed-core composition (pure tier + live components +
#     interop bridge, one module), and
#   * emit()'s live stc-go path when the document declares types alongside a
#     live component (a v3 provide method taking/returning a record — item 139).
# Record struct fields are emitted EXPORTED + json-tagged on EVERY v3 path now
# (item 390) — see `_v3_field_ident` / `_emit_v3_go_types`. This flag no longer
# gates the field export/tag (that was the `{}` json_stringify defect: the pure
# typed tier left fields unexported, so `encoding/json` dropped them). It still
# gates the component/method-body lowerings below (record literals, field
# access, ADT construction/match resolve against `_V3_TYPES` only in placement /
# live-typed mode). v1/v2 documents leave it False.
_V3_TYPED_COMPONENTS = False


def _reset_v3_typed_component_state() -> None:
    """Restore the per-emit component-tier globals to their module defaults.

    `_V3_MODE`, `_V3_TYPES` and `_V3_TYPED_COMPONENTS` are set at the top of
    every `emit()` / `emit_placement()` call and, per their own contract, are
    "never read outside a single call". Leaving them set past a call turns the
    component/method renderer's typed-core mode on for whatever runs next: a
    tool that pokes `_expr` directly (the dispatcher-conformance harness reads
    the tables' refused kinds this way) would then see a leaked v3 document's
    types and render a deliberately-refused kind like a bare `record` literal
    instead of raising the named tier-limit refusal. Reset them on the way out
    so each caller starts from the documented defaults regardless of what
    emitted before it. Every entry point re-initialises them on entry, so
    resetting to defaults here never changes a real emit's output."""
    global _V3_MODE, _V3_TYPES, _V3_TYPED_COMPONENTS
    global _UI_EXTERNS, _UI_METHOD_SCOPES, _COMP_NEEDS_UI
    global _JOURNAL_MODE
    _V3_MODE = False
    _V3_TYPES = {}
    _V3_TYPED_COMPONENTS = False
    _UI_EXTERNS = {}
    _UI_METHOD_SCOPES = {}
    _COMP_NEEDS_UI = False
    # issue #2009: same reasoning as the globals above -- `_emit` and
    # `_emit_v3_combined` each re-decide this on entry, so resetting it to the
    # default here only stops a leaked True from reaching a tool that pokes
    # `_host_runtime()` outside a real emit.
    _JOURNAL_MODE = False


def _go_type(t) -> str:
    """Map a revl type name to a Go type (value position)."""
    if t is None:
        return ""
    t = str(t).strip()
    if t in _PRIM:
        if t == "Int" and _V3_MODE:
            return "int64"
        return _PRIM[t]
    if t.startswith("List[") and t.endswith("]"):
        return "[]" + _go_type(t[5:-1])
    if t == "Any":
        # issue #1892: revl's `Any` wildcard erases to Go's `any`, as it does
        # in `_go_v3_type`. It used to fall through to `_camel`, which printed
        # the surface spelling into a service signature (`Raw(v Any) Any`) and
        # the package did not build (`undefined: Any`).
        return "any"
    if t == "Value":
        # issue #1923, the same defect one name over: `Value` (stdlib/value.rvl,
        # docs/stdlib-value.md) is the stdlib erased-dynamic type, a reserved
        # builtin that is never DECLARED — so it fell through to `_camel`, which
        # printed the surface spelling into a record field (`Value Value`) and
        # the package did not build (`undefined: Value`). Go's `any` is this
        # tier's spelling of the erased dynamic value, as it is for `Any` above
        # (rust's tier already erases `Value` to `cordis::Value`).
        return "any"
    if t.startswith("Result[") and t.endswith("]"):
        # issue #1892: a Result in value (parameter) position is the package's
        # `RevlResult[T, E]`, as `_go_v3_type` spells it. Return position
        # spreads to `(T, E, bool)` in `_go_return` and never reaches here.
        # Printing the surface spelling (`Settle(r Result[Int, Str])`) did not
        # build (`undefined: Result`). The rendered `RevlResult[` is what pulls
        # a Result preamble into the package.
        ok, err = _v3_split_generic(t[7:-1])
        return "RevlResult[%s, %s]" % (_go_type(ok), _go_type(err))
    if t.startswith("Opt[") and t.endswith("]"):
        # Value/parameter position: Opt lowers to a pointer `*T` (nil == None),
        # which carries the presence bit a bare `T` cannot. The (T, bool) tuple
        # form is return-position only (see _go_return); no scenario uses an
        # Opt value/param, so this pointer form is corpus-only.
        return "*" + _go_type(t[4:-1])
    if t.startswith("Map[") and t.endswith("]"):
        k, v = _v3_split_generic(t[4:-1])
        return "map[%s]%s" % (_go_type(k), _go_type(v))
    if t == "Row":
        return "Row"
    fn = _v3_split_fn_type(t)
    if fn is not None:
        # issue #1356: a function-typed position (a service method taking
        # `f: (Int, Str) -> Bool`) used to fall through to `_camel`, which
        # printed the surface spelling into the interface (`f (Int, Str) >
        # Bool`) and the package did not parse. The v3 renderer has had the
        # arm since it gained function types; this one never got it, because
        # before issue #1321 no document put a function-typed service method
        # beside the typed core.
        params, returns = fn
        rendered = ", ".join(_go_type(p) for p in params)
        return ("func(%s) %s" % (rendered, _go_return(_erase_async(returns)))).rstrip()
    # v3 typed-core: a declared user type (record/variant) renders with the
    # name `_emit_v3_go_types` gave it (_v3_ident, not _camel — snake_case
    # type names must agree between the declaration and every use site).
    generic = _v3_generic_variant(t, _V3_TYPES) if _V3_MODE else None
    if generic is not None:
        # issue #2471: an applied generic variant is its Go instantiation
        head, _params, args = generic
        rendered = ", ".join(_go_type(a) or "struct{}" for a in args)
        return "%s[%s]" % (_v3_ident(head, "type name"), rendered)
    if _V3_MODE and t in _V3_TYPES:
        return _v3_ident(t, "type name")
    # Unknown / user type: pass through as an exported identifier.
    return _camel(t)


def _go_return(t):
    """Return-position lowering. Opt[T] -> '(T, bool)'; Unit -> ''."""
    if t is None:
        return ""
    t = str(t).strip()
    if t.startswith("Opt[") and t.endswith("]"):
        return "(%s, bool)" % _go_type(t[4:-1])
    if t.startswith("Result[") and t.endswith("]"):
        # Result[T, E] -> (T, E, bool): the bool is the ok-flag. Ok(v) spreads
        # to `v, zeroE, true`; Err(e) to `zeroT, e, false`. No scenario returns
        # Result, so this branch is corpus-only (byte-identical preserved).
        ok, err = _v3_split_generic(t[7:-1])
        return "(%s, %s, bool)" % (_go_type(ok), _go_type(err))
    return _go_type(t)


def _go_zero(surface) -> str:
    """A Go zero value for a surface type — used to pad Opt/Result spreads."""
    gt = _go_type(surface)
    if gt in ("int", "int32", "int64", "float64"):
        return "0"
    if gt == "string":
        return '""'
    if gt == "bool":
        return "false"
    if gt.startswith("[]") or gt.startswith("map["):
        return "nil"
    return gt + "{}"


# --------------------------------------------------------------------------
# expression rendering
# --------------------------------------------------------------------------

# The struct receiver of a provide-impl method. `revl`-prefixed so a
# provide-method parameter can never collide with it — the same reserved-
# namespace convention the lifecycle-test receiver (`revlT`) uses so a user
# binding named `t` cannot shadow *testing.T. Before this the receiver was the
# bare `s`, so a provide method with a param named `s` (e.g. `fn area(s: Shape)
# -> Int`) emitted `func (s *C_k) Area(s Shape)` — Go rejects "s redeclared in
# this block" (roadmap item 147). Held as one constant so both `_Env` (which
# renders `<recv>.field` / `<recv>.cfg` / `<recv>.ctx`) and the method-signature
# emitter agree.
_METHOD_RECEIVER = "revlSelf"


class _Env:
    """Renders name references. `receiver` is '' at Apply top-level (bare
    locals) or the provide-impl method receiver (`_METHOD_RECEIVER`) inside a
    provide method, where names resolve to struct fields `<receiver>.<field>`."""

    def __init__(self, binds, reqs, config_fields, params=None, receiver=""):
        self.binds = set(binds)
        self.reqs = set(reqs)
        self.config_fields = set(config_fields)
        self.params = set(params or [])
        self.receiver = receiver
        # surface types of locals/params, for stdlib-method dispatch and the
        # `??` / ternary result-type inference.
        self.var_types: dict[str, str | None] = {}
        # `{binding: declared type}` a provide-method body hands each local
        # on to (`_method_flow_hints`); empty outside one.
        self.flow_hints: dict = {}
        self.method_body: list = []
        # item 113: the Go value type to instantiate the generic host Map with
        # at a `Map.new()` acquisition (`MapNew[int64]()`); set transiently by
        # the let-effect emitter, None everywhere else.
        self.map_new_value: str | None = None
        # issue #1592: inside a provide method whose impl holds the activation
        # frame, the frame expression a value-position call to an extern
        # declaring a `compensate` registers on; and the one call node an `emit`
        # statement registers itself (rendered bare, so it is not registered
        # twice).
        self.declared_frame: str | None = None
        self.declared_skip = None
        # issue #1369: inside a provide method that runs in a UI scope, the
        # local holding that scope (`_revlUi`). Its registrations and its
        # computer-use crossings go through it instead of the frame.
        self.ui_scope: str | None = None

    def _prefix(self) -> str:
        return (self.receiver + ".") if self.receiver else ""

    def name_ref(self, ident: str) -> str:
        if ident in self.params:
            return _safe_local(ident)
        if ident in self.binds:
            return self._prefix() + _bind_field(ident)
        if ident in self.reqs:
            return self._prefix() + _req_field(ident)
        # Fall back to a bare local (e.g. a let bind not tracked).
        return _safe_local(ident)

    def config_ref(self, field: str) -> str:
        base = (self.receiver + ".cfg") if self.receiver else "cfg"
        return "%s.%s" % (base, _camel(field))

    def req_ref(self, name: str) -> str:
        return self._prefix() + _req_field(name)

    def ctx_ref(self) -> str:
        return (self.receiver + ".ctx") if self.receiver else "ctx"


_GO_KEYWORDS = {"type", "range", "func", "map", "chan", "select", "go",
                "defer", "return", "var", "const", "package", "import"}

#: Names the emitted go code binds for the emitter at a scope a user binding
#: shares. Go has no identifier sigil a revl name cannot spell (unlike ts's
#: `$` or python's refused `_revl` namespace), so the collision is closed the
#: way rust closes `root`: the USER name moves one rung of the same injective
#: ladder and the emitter keeps the bare token.
#:
#: The function-scope half is the lifecycle driver's `revlT` receiver
#: parameter, the `root` context, the `_fibers` registry, the `_revlLoadOrder`
#: teardown order and the `_revlAt` step breadcrumb. A user `let` of any of
#: those spellings emitted a second declaration in the same block ("root
#: redeclared in this block", issue #3053).
#:
#: The call-step half (`_svc`, `_err`, `_r`, `_ok`) is block-scoped, but the
#: driver writes the call result to the USER's binding by name (`<bind> =
#: (_svc).Label()`), and a short declaration in the step's own block shadows
#: that name first, so a user binding of one of these spellings made the
#: assignment target the wrong variable (a go build type error). `_f`, `i`,
#: `_i` and `_j` stay unreserved: their shadows are never read as a user value.
#: issue #3095 adds the component activation/provide-impl scaffolding a
#: `let-effect` bind shares scope with: `ctx` is the activation's
#: `*stc.Context` and the impl's own field, `cfg` the config struct, the rest
#: are the emitted frames, method receiver and apply results.
_EMITTER_RESERVED = {
    "revlT", "root", "_fibers", "_revlLoadOrder", "_revlAt",
    "_svc", "_err", "_r", "_ok",
    "ctx", "cfg", "err", "revlFrame", "revlJournal", "revlSelf",
    "_revlUi", "_revlApplyInv", "_revlApplyErr",
}

# Issue #3168: the go tier lowers arithmetic, string, list and Opt operations to
# package-level helpers spelled `revl<Upper>...` (`revlAdd`, `revlSub`,
# `revlStrIndex`, `revlListPush`, ...) and the lifecycle scaffolding to
# `revl*`/`_revl*`. A user `let` or parameter of one of those spellings is a Go
# binding INSIDE the function, so the emitter's own bare helper call binds the
# user's closure instead: `let revlSub = (..) => 0; return a - b` returned 0 and
# the overflow trap was gone. The whole namespace is therefore unspellable from
# a user name, the same rule the ts tier's `_TS_HELPER_PREFIX_RE` applies
# (issue #3179) and java's `_REVL_NAMESPACE_RE` (issue #3160). The root-stripped
# ladder below keeps the rename injective (`revlSub` -> `revlSub_`,
# `revlSub_` -> `revlSub__`).
_REVL_HELPER_PREFIX_RE = re.compile(r"^(?:revl[A-Z]|REVL_|_revl|_REVL)")


def _safe_local(name: str) -> str:
    """Rename a revl identifier that collides with a *Go* keyword (or a name
    the emitted lifecycle driver binds at the user's scope) so it emits as a
    usable Go local (roadmap item 165, issue #3053).

    The rename must be a pure function of the name (declaration site and use
    sites agree without a table) AND INJECTIVE: two distinct revl identifiers
    may never land on one Go identifier. The naive "`n + '_'` if reserved" map
    is pure but not injective — it sends `func` to `func_` and leaves the
    equally legal revl identifier `func_` alone, so both reach `func_`. Here
    that breaks loudly (`go build` reports "no new variables on left side of
    :="), but the python tier silently CAPTURES on the same shape, so the rule
    is fixed identically on every tier rather than left to a downstream
    compiler CI does not run.

    The injective rule: escape a name iff the name OR any name reachable from
    it by dropping trailing `_` is a Go keyword, an `_EMITTER_RESERVED` name or
    a helper-namespace name (`_REVL_HELPER_PREFIX_RE`), and escape it by exactly
    ONE `_`. Names whose underscore-stripped root is reserved shift up one rung
    of the `kw`/`kw_`/`kw__` ladder (`func` -> `func_`, `func_` -> `func__`),
    which is injective; every other name is returned unchanged and can never
    equal a shifted name, because a shifted name's root is reserved and an
    unchanged name's root is not. The output is never itself reserved: no member
    of `_GO_KEYWORDS` or `_EMITTER_RESERVED` ends in `_`. Only a name whose root
    is reserved can change, so a program that binds no reserved name emits
    byte-identically to before; binding one of the driver's own spellings now
    moves the USER name one rung clear (issue #3053)."""
    n = str(name)
    root = n
    while root:
        if (root in _GO_KEYWORDS or root in _EMITTER_RESERVED
                or _REVL_HELPER_PREFIX_RE.match(root) is not None):
            return n + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return n


def _bind_field(name: str) -> str:
    """The Go spelling of a component `let-effect` bind.

    `_lower_camel` drops the trailing underscores the frontend's `_safe_name`
    added to keep binders apart, so the raw binder `ctx` and the escaped one
    `ctx_` both spelled `ctx`, and `ctx` is also the activation's context
    parameter and the provide impl's own field. Preserve the trailing rung and
    escape the component scaffolding through `_safe_local`'s ladder; a bind
    that lands on no reserved name is unchanged, so ordinary output is
    byte-identical (issue #3095).
    """
    return _safe_local(_lower_camel(str(name))
                       + "_" * (len(str(name)) - len(str(name).rstrip("_"))))


def _req_field(name: str) -> str:
    """The struct field / local a `requires` key introduces. Keyed off the
    BINDING, which is a pure function of the key, so the declaring site (which
    iterates the raw keys) and every use site (an IR `req` node carries the
    binding) spell it identically without a table."""
    return _lower_camel(_key_binding(name))


#: The trapping Int operators of a component method body and the checked
#: helper each one renders through (docs/arithmetic.md).
_COMP_CHECKED_INT_OPS = {"+": "revlAdd", "-": "revlSub", "*": "revlMul"}

#: The same for Int32: each traps at the i32 edge (issue #2262).
_COMP_CHECKED_INT32_OPS = {"+": "revlAddI32", "-": "revlSubI32", "*": "revlMulI32"}


class _CompBinCtx:
    """`_binop`'s view of a component/method body (`_expr`).

    Operand types come from `_comp_infer` over `env`, and a helper the text
    uses sets the module-level `_COMP_NEEDS_*` flag the component prelude
    reads (issue #2198)."""

    def __init__(self, node, env: _Env):
        self.node = node
        self.env = env

    def operand_type(self, side: str):
        return _comp_infer(self.node.get(side), self.env)

    def checked_int(self, op: str, left: str, right: str) -> str:
        return _comp_checked_int(_COMP_CHECKED_INT_OPS[op], left, right)

    def checked_int32(self, op: str, left: str, right: str) -> str:
        return _comp_checked_int32(_COMP_CHECKED_INT32_OPS[op], left, right)

    def need_float_div(self) -> None:
        global _COMP_NEEDS_FLOAT_DIV
        _COMP_NEEDS_FLOAT_DIV = True

    def need_float_rem(self) -> None:
        global _COMP_NEEDS_FLOAT_REM
        _COMP_NEEDS_FLOAT_REM = True


class _V3BinCtx:
    """`_binop`'s view of a v3 body (`_go_v3_expr`).

    Operand types come from `_go_v3_infer_type`, and a helper the text uses
    sets its flag on the `_V3GoCtx` the v3 prelude reads."""

    def __init__(self, node, ctx: "_V3GoCtx"):
        self.node = node
        self.ctx = ctx

    def operand_type(self, side: str):
        return _go_v3_infer_type(self.node.get(side), self.ctx)

    def checked_int(self, op: str, left: str, right: str) -> str:
        self.ctx.needs_overflow = True
        return f"{_COMP_CHECKED_INT_OPS[op]}({left}, {right})"

    def checked_int32(self, op: str, left: str, right: str) -> str:
        self.ctx.needs_overflow32 = True
        return f"{_COMP_CHECKED_INT32_OPS[op]}({left}, {right})"

    def need_float_div(self) -> None:
        self.ctx.needs_float_div = True

    def need_float_rem(self) -> None:
        self.ctx.needs_float_rem = True


def _binop(op: str, left: str, right: str, operands, ctx) -> str:
    """Render a `bin` node from its rendered operand texts.

    THE arithmetic, shift and comparison rendering of this tier, keyed on the
    `operands` annotation, so one expression means the same thing in a `fn`
    and in a provide method (docs/arithmetic.md). Both expression renderers
    call it after rendering the operands: `_go_v3_expr` with a `_V3BinCtx`,
    the component `_expr` with a `_CompBinCtx`. `??` and structural equality
    stay with each renderer, because their Opt and value shapes differ.
    """
    if operands == "Float":
        # A Float operation: an Int or Int32 operand widens into it.
        if ctx.operand_type("left") in ("Int", "Int32"):
            left = f"float64({left})"
        if ctx.operand_type("right") in ("Int", "Int32"):
            right = f"float64({right})"
    if op in ("+", "-", "*") and operands == "Int":
        # Int overflow traps (docs/arithmetic.md). Go has no checked
        # arithmetic in the standard library, so the helpers detect it.
        return ctx.checked_int(op, left, right)
    if op in ("+", "-", "*") and operands == "Int32":
        # Int32 traps at the i32 edge; Go's int32 wraps, so the helpers
        # detect it exactly as the i64 ones do (docs/arithmetic.md).
        return ctx.checked_int32(op, left, right)
    if op == "/":
        # `/` is true division and yields Float (docs/arithmetic.md). Go
        # `/` on two int64 is integer division, and a *constant* `1.0/0.0`
        # is a compile error where IEEE defines +Inf: the helper makes it
        # a runtime float division, which is both.
        ctx.need_float_div()
        if operands in ("Int", "Int32"):
            return f"revlDiv(float64({left}), float64({right}))"
        return f"revlDiv({left}, {right})"
    if op == "%" and operands == "Float":
        # Go's `%` is not DEFINED on float64 (issue #721). `math.Mod` is the
        # IEEE `fmod` the other tiers compute, zero divisor (NaN) included.
        ctx.need_float_rem()
        return f"math.Mod({left}, {right})"
    if op in ("<<", ">>"):
        # Int32 shift: mask the count to 0..31 as an unsigned value, because
        # Go neither masks the count nor accepts a negative signed one. `<<`
        # drops the high bits (int32 two's complement); `>>` on the signed
        # int32 is arithmetic (docs/arithmetic.md, item 366).
        return f"({left} {op} (uint32({right}) & 31))"
    return f"({left} {_V3_GO_BIN_OPS[op]} {right})"

def _comp_checked_int(helper: str, left: str, right: str) -> str:
    """Render a checked Int `+ - *` (or unary `-` as `0 - x`) in a component
    method body.

    The method renderer writes into an `_Env` rather than into the typed-core
    ctx the prelude reads, so the flag the prelude consults is the component
    one (issue #2198). `_PRIM` renders revl `Int` as Go's `int` on the
    ir_version 1/2 component tier and as `int64` on the v3 one, and the checked
    helpers are int64, so the narrow tier converts in and back out."""
    global _COMP_NEEDS_OVERFLOW
    _COMP_NEEDS_OVERFLOW = True
    if _go_type("Int") == "int64":
        return "%s(%s, %s)" % (helper, left, right)
    return "int(%s(%s, %s))" % (helper, _comp_int64(left), _comp_int64(right))


def _comp_checked_int32(helper: str, left: str, right: str) -> str:
    """Render a checked Int32 `+ - *` (or unary `-` as `0 - x`) in a component
    method body. Go's `int32` operators wrap; the helpers compute in int64 and
    re-impose the bound through `revlToI32` (docs/arithmetic.md). Int32 is
    `int32` on every component tier, so no conversion is needed (issue
    #2262)."""
    global _COMP_NEEDS_OVERFLOW32, _COMP_NEEDS_ARITH32
    _COMP_NEEDS_OVERFLOW32 = True
    _COMP_NEEDS_ARITH32 = True
    return "%s(%s, %s)" % (helper, left, right)


def _comp_int64(operand: str) -> str:
    """Widen a narrow-tier `int` operand to the helpers' int64. An untyped
    decimal constant (the `0` of unary minus, a literal operand) converts
    implicitly in Go, so it is left as written."""
    return operand if operand.isdigit() else "int64(%s)" % operand


def _expr(node, env: _Env, expected=None) -> str:
    """Render one expression in a component/method body.

    Post-D1 convergence: this is the single expression renderer for the stc-go
    tier. It resolves names through `env` (params / struct fields / config /
    reqs) and handles the full surface expression set — bin/un/if/list/index/
    stdlib-builtin/Opt-Result construction — mirroring the pure v3 renderer
    (`_go_v3_expr`) but in the environment-aware, tuple-Opt world of a live
    component. `expected` is the surface type the value flows into (a method's
    declared return type, a let's inferred type), used for `??`/ternary result
    typing.
    """
    if not isinstance(node, dict):
        raise EmitError("expr must be an object: %r" % (node,))
    # A coercion site marked by the frontend (docs/arithmetic.md): go's
    # untyped-constant rule used to absorb Int -> Float silently, and this
    # component renderer (separate from `_go_v3_expr`) used to read only that
    # marker, so `a: Int32 == 3` reached the operator as int32 against int64
    # and go did not build (issue #2715). Both conversions are spelled here
    # exactly as the v3 renderer spells them.
    if node.get("widen") in ("Float", "Int"):
        inner = {k: v for k, v in node.items() if k != "widen"}
        return ("float64(%s)" if node.get("widen") == "Float"
                else "int64(%s)") % (_expr(inner, env, expected),)
    kind = node.get("kind")
    if kind == "name":
        return env.name_ref(node["id"])
    if kind == "var":  # pure-tier name shape, seen inside v3 documents
        if node.get("name") == "None":
            # issue #1627: a `None` in a value position (an argument, a record
            # field, a list element) is the same construction `Some(x)` is
            # refused for above; `return None` never reaches here (the return
            # path spreads it into the tuple convention). It used to render
            # as `None`, which `go build` refused as an undefined name.
            raise EmitError(_OPT_VALUE_REFUSAL)
        return env.name_ref(node.get("name") or node.get("id"))
    if kind == "config":
        return env.config_ref(node["field"])
    if kind == "req":
        return env.req_ref(node["name"])
    if kind == "host":
        fn = node["fn"]  # e.g. "Pool.open" -> PoolOpen
        recv, _, meth = fn.partition(".")
        go = _camel(recv) + _camel(meth)
        args = ", ".join(_expr(a, env) for a in node.get("args", []))
        # item 113: the host Map is generic; Go cannot infer `V` from the
        # argument-less constructor, so pin it explicitly (`MapNew[int64]()`).
        # The value type is supplied by the enclosing let-effect; a Map.new with
        # no learned type falls back to `string` (the historical surface).
        if fn == "Map.new":
            return "%s[%s](%s)" % (go, getattr(env, "map_new_value", None)
                                   or "string", args)
        if recv == "Stream":
            # item 130: `Stream.source()` opens a stream provider; the host
            # runtime carrying it is emitted only when a document reaches a
            # stream (see `_COMP_NEEDS_STREAM`).
            _flag_stream()
            # §4.5: a provider-side `replay(…)` declaration. The last-n form
            # is lowered (the source holds that many items), and the durable
            # cursor is refused by name rather than dropped: a declared cursor
            # nothing can resume is exactly the vacuous durability claim §4.5
            # keeps off the wire, one end earlier than the consumer's request.
            count = _replay_count(node, "cordis-go")
            if count is not None:
                return "%s(%d)" % (go, count)
        return "%s(%s)" % (go, args)
    if kind == "subscribe":
        # item 130 Slice 3 (design §4.6, the go row): this tier ERASES the async
        # color — `next` is a blocking two-case `select` on the item channel and
        # the CANCEL channel, and `close` closes the cancel channel. So the
        # bracket inverse is reachable off the teardown goroutine even while a
        # `next` is parked: teardown never has to wait for the provider.
        _flag_stream()
        replay = _replay_count(node, "cordis-go")
        stream = _stream_chain(node.get("stream") or {},
                               node.get("stages") or [], env, "cordis-go")
        policy = node.get("policy") or "error"
        capacity = int(node.get("buffer") or 0)
        # §4.5: a last-n request opens through `StreamSubscribeReplay`, which
        # delivers the provider's held backlog ahead of any live item. A
        # replay-free subscription keeps the exact `StreamSubscribe` call.
        if replay is None:
            call, head = "StreamSubscribe", "%s" % stream
        else:
            call, head = "StreamSubscribeReplay", "%s, %d" % (stream, replay)
        # §8's `block` drain WINDOW. `StreamSubscribe` is VARIADIC in the
        # window, so a subscription that declares none emits the exact
        # three-argument call it always has — the same shape the py reference
        # keeps by defaulting `drain_ms` to None and the ts tier by appending an
        # options object only when something is declared.
        drain = node.get("drain")
        if drain is None:
            return "%s(%s, %s, %d)" % (call, head, _go_string(policy), capacity)
        _flag_stream_drain()
        return "%s(%s, %s, %d, %d)" % (
            call, head, _go_string(policy), capacity, int(drain))
    if kind == "call":
        # A built-in Opt/Result constructor arriving as call(callee=Some, ...).
        callee = node.get("callee")
        if callee is not None:
            # A method call on an expression: `<recv>.<method>(args)`. The 2.0
            # dialect spells this `callee = field(target=<recv>, name=<method>)`
            # — the shape the instance accessor `s.<key>.method(..)` produces
            # (the `field`'s target is the `instance-get`). The component
            # dialect's own method call arrives via `target`/`method` below, so
            # `field` here is unambiguously a method selector, not struct-field
            # access. (Record field access IS lowered on this tier, but only on
            # the v3 typed-components path, and it arrives as a bare `field`
            # node rather than as a call callee. See the `kind == "field"` arm.)
            if callee.get("kind") == "field":
                recv = _expr(callee.get("target"), env)
                meth = _camel(callee.get("name"))
                args = ", ".join(_expr(a, env) for a in node.get("args", []))
                return "%s.%s(%s)" % (recv, meth, args)
            nm = callee.get("name") or callee.get("id")
            if nm in ("Some", "None", "Ok", "Err"):
                raise EmitError(
                    "Opt/Result construction is only supported in return "
                    "position on the cordis-go tier (got a bare value) - the "
                    "component world spells an Opt VALUE as `*T` and nothing "
                    "in it consumes one; lift it into a helper fn instead"
                )
            src = _expr(callee, env)
            args = ", ".join(_expr(a, env) for a in node.get("args", []))
            return "%s(%s)" % (src, args)
        target = _expr(node["target"], env)
        meth = _camel(node["method"])
        args = ", ".join(_expr(a, env) for a in node.get("args", []))
        return "%s.%s(%s)" % (target, meth, args)
    if kind == "format":
        arg_nodes = node.get("args", [])
        return _format(node["template"],
                       [_expr(a, env) for a in arg_nodes],
                       [_comp_infer(a, env) for a in arg_nodes])
    if kind == "str":
        return _go_string(node.get("value", ""))
    if kind == "int":
        return str(int(node.get("value", 0)))
    if kind == "bool":
        return "true" if node.get("value") else "false"
    if kind == "lit":
        return _go_literal(node.get("value"))
    if kind == "bin":
        op = node.get("op")
        if op == "??":
            # Opt[T] ?? T -> unwrap the (value, ok) tuple inline. The Opt is a
            # multi-value expression (a service/host call), so bind it first.
            gt = (_go_type(expected) if expected
                  else _go_type(_comp_infer(node.get("right"), env)) or "any")
            left_node = node["left"]
            if left_node.get("kind") == "field" and left_node.get("opt"):
                # issue #1627: an Opt FIELD of a declared record is the
                # record's `RevlOpt[T]` struct, neither the `*T` the read
                # form below dereferences nor the `(T, bool)` a call returns;
                # `go build` refused the `_v != nil` this rendered.
                raise EmitError(_OPT_VALUE_REFUSAL)
            left = _expr(left_node, env)
            right = _expr(node["right"], env, _comp_infer(node.get("right"), env))
            if left_node.get("kind") not in ("call", "host", "builtin", "fn"):
                # issue #1356: an Opt that is READ rather than CALLED (a
                # config field like `config.limit ?? 0`, a struct field, a
                # local) holds the VALUE-position form `*T` (`_go_type`), not
                # `(T, bool)` a service or host call returns (`_go_return`).
                # Destructuring one with `_v, _ok :=` is Go's "2 variables but
                # 1 value"; the presence bit is the pointer being non-nil.
                return ("func() %s { if _v := %s; _v != nil { return *_v }; "
                        "return %s }()" % (gt, left, right))
            return ("func() %s { _v, _ok := %s; if _ok { return _v }; "
                    "return %s }()" % (gt, left, right))
        if op not in _V3_GO_BIN_OPS:
            raise EmitError("unsupported binary operator: %r" % (op,))
        left = _expr(node["left"], env)
        right = _expr(node["right"], env)
        if op in ("==", "===", "!=", "!=="):
            # revl equality is structural (syntax-2.0 §3.4). Go `==` does not
            # build on a slice and compares a pointer by identity, so an
            # operand known to be non-scalar goes through `revlEq`, as it does
            # in `_go_v3_expr`.
            types = (_comp_infer(node.get("left"), env),
                     _comp_infer(node.get("right"), env))
            if any(t is not None and t not in _GO_SCALARS for t in types):
                global _COMP_NEEDS_EQ
                _COMP_NEEDS_EQ = True
                call = "revlEq(%s, %s)" % (left, right)
                return call if op in ("==", "===") else "(!%s)" % call
        return _binop(op, left, right, node.get("operands"), _CompBinCtx(node, env))
    if kind == "un":
        operand = _expr(node.get("operand"), env)
        if node.get("op") == "!":
            return "(!%s)" % operand
        if node.get("op") == "~":
            # Int32 bitwise complement (item 366): Go's unary `^`.
            return "(^%s)" % operand
        if node.get("op") == "-":
            if node.get("operands") == "Int":
                # `-x` is `0 - x`; negating Int.MIN overflows, so it traps
                # through the same checked subtraction as any Int `-`
                # (docs/arithmetic.md; wasm lowers `-x` the same way).
                return _comp_checked_int("revlSub", "0", operand)
            if node.get("operands") == "Int32":
                # negating Int32.MIN overflows the same way (issue #2262)
                return _comp_checked_int32("revlSubI32", "0", operand)
            return "(-%s)" % operand
        raise EmitError("unsupported unary operator: %r" % (node.get("op"),))
    if kind == "if":  # ternary
        gt = (_go_type(expected) if expected
              else _go_type(_comp_infer(node.get("then"), env))
              or _go_type(_comp_infer(node.get("else"), env)) or "any")
        cond = _expr(node.get("cond"), env)
        then = _expr(node.get("then"), env, expected)
        els = _expr(node.get("else"), env, expected)
        return ("func() %s { if %s { return %s }; return %s }()"
                % (gt, cond, then, els))
    if kind == "list":
        elem = None
        if isinstance(expected, str) and expected.startswith("List[") and expected.endswith("]"):
            elem = expected[5:-1]
        items = node.get("items") or []
        if elem is None and items:
            elem = _v3_list_elem([_comp_infer(it, env) for it in items],
                                 _V3_TYPES)
        go_elem = _go_type(elem) if elem else "any"
        # issue #2471: the element type is each item's flow target, so a
        # nullary `Nn` in `[Jj(n), Nn]` builds an `MbNn[int64]`
        rendered = ", ".join(_expr(it, env, elem) for it in items)
        return "[]%s{%s}" % (go_elem, rendered)
    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map): same positional-inference
        # limit as the v3 tier — refuse rather than mis-emit. The pin is the
        # expected Map type: a typed fn return/parameter, or the annotated
        # `let/var x: Map[K, V] = Map.empty()` the frontend threads onto the
        # node as `expected` (roadmap 76b) — the author's own annotation.
        if expected is None:
            expected = node.get("expected")
        if isinstance(expected, str) and expected.startswith("Map[") and expected.endswith("]"):
            k, v = _v3_split_generic(expected[4:-1])
            return "map[%s]%s{}" % (_go_type(k), _go_type(v))
        raise EmitError(
            "an untyped empty Map needs an expected Map type on this tier "
            "(Go infers literals positionally, not from later use) - pin it "
            "via a typed fn return, or an annotated `let`/`var` "
            "declaration (the positions this tier actually reads)")
    if kind == "index":
        return "%s[%s]" % (_expr(node.get("target"), env),
                           _expr(node.get("index"), env))
    if kind == "builtin":
        target_node = node.get("target")
        target = _expr(target_node, env)
        args = [_expr(a, env) for a in node.get("args") or []]
        return _comp_builtin(node.get("method"),
                             _comp_infer(target_node, env), target, args)
    if kind == "instance-get":
        return _instance_get_expr(node, env)
    if kind == "spawn":
        return _spawn_expr(node, env)
    if kind == "field":
        # `.length` on a sized value — the one field the frontend produces on
        # a non-record in component positions (a pure fn body spells the same
        # access as the `len` node). Records are a v3 typed-core surface: with
        # the document's declared types in scope (placement mode) a field
        # access on a record lowers to the struct field; otherwise it is a
        # named tier limit rather than a silent fall-through.
        if node.get("name") == "length":
            global _COMP_NEEDS_STDLIB
            _COMP_NEEDS_STDLIB = True
            target_node = node.get("target")
            target = _expr(target_node, env)
            rt = _comp_infer(target_node, env)
            return ("revlStrLen(%s)" if rt == "Str" else "revlListLen(%s)") % target
        if _V3_MODE and _V3_TYPED_COMPONENTS:
            target_node = node.get("target")
            tt = _comp_infer(target_node, env)
            if isinstance(tt, str) and tt in _V3_TYPES \
                    and _V3_TYPES[tt].get("kind") == "record":
                target = _expr(target_node, env)
                if target_node.get("kind") not in ("name", "var", "call", "host",
                                                    "instance-get", "index", "field"):
                    target = "(%s)" % target
                return "%s.%s" % (target, _v3_field_ident(node.get("name")))
        raise EmitError(
            "field access is only lowerable on a sized value's `.length` "
            "in the stc-go component world (records need a declared record "
            "type, and this document declares none) - declare the record "
            "type, which moves the document to the v3 combined path where "
            "the type and the component are rendered together, or lift it "
            "into a helper fn instead")
    if kind == "fn":
        # a call to a top-level `fn` by name (component dialect). In the v3
        # typed-core world a document declaring a pure `fn` AND a component
        # routes to the combined path (`_emit_v3_combined`, reached from both
        # `emit` and `emit_placement`), where the fn is a real declaration the
        # method body can call; otherwise unreachable in practice — a named
        # tier limit beats a fall-through.
        name = _v3_ident(node.get("name"), "function")
        args = ", ".join(_expr(a, env) for a in node.get("args") or [])
        call = "%s(%s)" % (name, args)
        if _is_ui_crossing(node, env) and node is not env.declared_skip:
            # issue #1369: a computer-use crossing in a value position
            return _ui_cross_call(node, call, env, _declared_comp(node))
        return _declared_call(node, call, env)
    if kind == "record":
        # v3 typed-core only: a record literal needs the document's declared
        # record type for its field set (the v1/v2 tier carries none).
        if not (_V3_MODE and _V3_TYPED_COMPONENTS and _V3_TYPES):
            raise EmitError(
                "record is not lowerable in the stc-go component world "
                "(ir_version 1/2 documents carry no record/ADT types, and this "
                "tier has no record lowering in component bodies) - "
                "lift it into a helper fn instead")
        fields = node.get("fields") or []
        tname = _v3_record_type_for_fields([k for k, _ in fields])
        body = ", ".join(
            "%s: %s" % (_v3_field_ident(k), _expr(v, env)) for k, v in fields)
        return "%s{%s}" % (tname, body)
    if kind == "adt":
        case = node.get("case")
        if _V3_MODE and _V3_TYPED_COMPONENTS and case in _v3_case_layout():
            return _v3_comp_construct(node, env, expected)
        raise EmitError(_OPT_VALUE_REFUSAL)
    if kind == "match":
        if _V3_MODE:
            # v3 method bodies: user ADTs lower to a type switch (needs the
            # declared types, only present in placement mode); Opt/Result lower
            # against the tuple convention and work in any v3 component.
            return _go_comp_match(node, env, expected)
        raise EmitError(
            "match is not lowerable in the stc-go component world yet "
            "(ir_version 1/2 documents carry no record/ADT types, and this "
            "tier has no match lowering in component bodies) - "
            "lift it into a helper fn instead")
    if kind in ("arrow", "optfield", "optcall"):
        raise EmitError(
            f"{kind} is not lowerable in the stc-go component world yet "
            f"(ir_version 1/2 documents carry no record/ADT types, and this "
            f"tier has no match/arrow/`?.` lowering in component bodies) - "
            f"lift it into a helper fn instead")
    if kind == "record_update":
        # functional record update (docs/records.md §2), v3 typed-core only as
        # `record` above. Go structs are values, so `_r := base` is the copy:
        # the base is evaluated once, then each replacement left to right,
        # inside an IIFE so the update stays an expression.
        if not (_V3_MODE and _V3_TYPED_COMPONENTS and _V3_TYPES):
            raise EmitError(
                "record_update is not lowerable in the stc-go component world "
                "(ir_version 1/2 documents carry no record/ADT types, and this "
                "tier has no record lowering in component bodies) - "
                "lift it into a helper fn instead")
        base_node = node.get("base")
        tt = _comp_infer(base_node, env)
        if not (isinstance(tt, str) and tt in _V3_TYPES
                and _V3_TYPES[tt].get("kind") == "record"):
            raise EmitError(
                "functional record update needs the base's declared record "
                "type, which this position does not name - bind the base to "
                "a typed local first")
        assigns = "".join(
            "_r.%s = %s; " % (_v3_field_ident(k), _expr(v, env))
            for k, v in node.get("updates") or [])
        return ("func() %s { _r := %s; %sreturn _r }()"
                % (_go_type(tt), _expr(base_node, env), assigns))
    raise EmitError("unsupported expr kind: %r" % (kind,))


def _v3_field_ident(field: str) -> str:
    """Record struct field name in Go: EXPORTED (UpperCamel) on every path
    (item 390). `encoding/json` only marshals exported fields, so an unexported
    field made `json_stringify(record)` return `{}` on the go tier while py/ts
    emitted the real object; exporting the field (paired with a `json:"<revl>"`
    tag in `_emit_v3_go_types` that preserves the source field name in the wire
    bytes) makes records byte-identical across tiers. The exported spelling is
    used at EVERY site — struct declaration, literal construction, and field
    read/write — so record round-trips stay consistent. Capitalizing also
    sidesteps the `_v3_ident` reserved-word mangling: no Go keyword is
    UpperCamel, so `_camel` never collides with one."""
    return _camel(field)


def _v3_record_type_for_fields(fields) -> str:
    """The declared record type whose field set is exactly `fields`, or a
    named EmitError (mirrors `_V3GoCtx.record_type_for_fields` over the
    module-level `_V3_TYPES`)."""
    key = tuple(sorted(fields))
    match: str | None = None
    for name, spec in _V3_TYPES.items():
        if spec.get("kind") == "record" \
                and tuple(sorted(spec.get("fields") or {})) == key:
            if match is not None:
                raise EmitError(
                    "cannot infer Go struct type for record literal with "
                    f"fields {sorted(fields)!r} — more than one declared "
                    "record has exactly those fields"
                )
            match = name
    if match is None:
        raise EmitError(
            "cannot infer Go struct type for record literal with fields "
            f"{sorted(fields)!r} — no record declared in this document has "
            "exactly those fields"
        )
    return _v3_ident(match, "type name")


def _v3_case_layout() -> dict[str, tuple[str, str | None]]:
    """case name -> (ADT type name, payload surface), across every declared
    variant. First declaration wins; ambiguous case names are resolved by the
    node's own `type` key at the call site (the checker freezes it)."""
    out: dict[str, tuple[str, str | None]] = {}
    for name, spec in _V3_TYPES.items():
        if spec.get("kind") != "variant":
            continue
        for case in spec.get("cases") or []:
            cname = case.get("name")
            if cname not in out:
                out[cname] = (name, case.get("payload"))
    return out


def _v3_case_payload(adt: str, case: str) -> str | None:
    """The payload surface of one case of a declared variant, else None."""
    spec = _V3_TYPES.get(adt) or {}
    for c in spec.get("cases") or []:
        if c.get("name") == case:
            return c.get("payload")
    return None


def _v3_comp_applied(adt: str, case: str, expected, arg_nodes, env: _Env):
    """`(instantiation, payload)` of a component-body construction of `case`:
    for a generic variant the type arguments come from `expected` when it is
    the same variant, else from the payload argument (issue #2471); for any
    other variant `(adt, declared payload)`."""
    payload = _v3_case_payload(adt, case)
    generic = _v3_generic_variant(adt, _V3_TYPES)
    if generic is None:
        return adt, payload
    head, params, _args = generic
    bound: dict = {}
    want = _v3_generic_variant(expected, _V3_TYPES)
    if want is not None and want[0] == head:
        bound.update({p: a for p, a in zip(params, want[2]) if a != "any"})
    if arg_nodes and payload is not None:
        _v3_unify(payload, _comp_infer(arg_nodes[0], env), params, bound)
    args = [bound.get(p) or "any" for p in params]
    return (f"{head}[{', '.join(args)}]",
            _v3_subst(payload, dict(zip(params, args))))


def _v3_comp_case_type(instance: str, case: str) -> str:
    """The Go case struct of `case` under `instance`: `MbJj[int64]` for
    `Mb[Int]`, `StepFinal` for a monomorphic `Step`."""
    generic = _v3_generic_variant(instance, _V3_TYPES)
    head = generic[0] if generic is not None else instance
    struct = "%s%s" % (_v3_ident(head, "type name"), case)
    if generic is None:
        return struct
    return struct + _go_type(instance)[len(_v3_ident(head, "type name")):]


def _v3_comp_construct(node, env: _Env, expected=None) -> str:
    """A user-ADT construction in a component body: `<Variant><Case>{Value: ..}`
    (or `<Variant><Case>{}` for a nullary case) — mirroring
    `_go_v3_construct`'s user-variant branch, the tagged-union shape the v3
    tier emits (`type Step = Final(Str) | NeedTool(..)` -> `StepFinal{...}`)."""
    case = node.get("case")
    layout = _v3_case_layout()
    adt = node.get("type") or layout.get(case, (None, None))[0]
    if not adt or adt not in _V3_TYPES \
            or _V3_TYPES[adt].get("kind") != "variant":
        raise EmitError(
            f"cannot resolve ADT case {case!r} to a declared variant")
    arg_nodes = node.get("args") or []
    instance, payload = _v3_comp_applied(adt, case, expected, arg_nodes, env)
    _v3_refuse_unbound(instance, case, _V3_TYPES)
    args = [_expr(a, env, payload) for a in arg_nodes]
    struct = _v3_comp_case_type(instance, case)
    if payload is None:
        if args:
            raise EmitError(f"variant case `{case}` takes no payload")
        return "%s{}" % struct
    if len(args) != 1:
        raise EmitError(f"variant case `{case}` takes exactly one payload")
    return "%s{Value: %s}" % (struct, args[0])


def _comp_arm_binding(st, pattern) -> str | None:
    """The surface type a match arm's `bind` takes: the case payload for a
    user-variant or Opt/Result case, the scrutinee itself for `_`."""
    if pattern == "_":
        return st
    if isinstance(st, str) and st.startswith("Opt[") and st.endswith("]"):
        return st[4:-1] if pattern == "Some" else None
    if isinstance(st, str) and st.startswith("Result[") and st.endswith("]"):
        parts = _v3_split_generic(st[7:-1])
        if len(parts) == 2:
            return parts[0] if pattern == "Ok" else parts[1] if pattern == "Err" \
                else None
        return None
    generic = _v3_generic_variant(st, _V3_TYPES)
    if generic is not None:
        head, params, args = generic
        return _v3_subst(_v3_case_payload(head, pattern), dict(zip(params, args)))
    adt = st if (isinstance(st, str) and st in _V3_TYPES) \
        else _v3_case_layout().get(pattern, (None, None))[0]
    return _v3_case_payload(adt, pattern) if adt in _V3_TYPES else None


def _comp_infer_match(node, env: _Env):
    """The value type of a component-body `match`: its first arm whose body
    infers one (issue #1834)."""
    st = _comp_infer(node.get("scrutinee"), env)
    for arm in node.get("arms") or []:
        bind = arm.get("bind")
        saved = dict(env.var_types)
        try:
            if bind and bind != "_":
                bound = _comp_arm_binding(st, arm.get("pattern"))
                if bound:
                    env.var_types[bind] = bound
            found = _comp_infer(arm.get("body"), env)
        finally:
            env.var_types = saved
        if found:
            return found
    return None


def _go_comp_match(node, env: _Env, expected) -> str:
    """A `match` in a component/method body (v3 typed-core placement).

    User ADTs lower to the same sealed-interface type switch the pure tier
    uses; Opt/Result lower against the stc-go tuple convention (`(T, bool)` /
    `(T, E, bool)`), so their scrutinee must be a multi-value call. Both are
    immediately-applied func literals, so the whole match is one Go
    expression exactly like the pure tier's `_go_v3_match`."""
    scrut_node = node.get("scrutinee")
    st = _comp_infer(scrut_node, env)
    arms = node.get("arms") or []
    exp_t = _go_type(expected) if expected else None
    if not exp_t:
        for arm in arms:
            exp_t = _go_type(_comp_infer(arm.get("body"), env))
            if exp_t:
                break
    exp_t = exp_t or "any"

    is_opt = isinstance(st, str) and st.startswith("Opt[") and st.endswith("]")
    is_result = isinstance(st, str) and st.startswith("Result[") and st.endswith("]")
    if is_opt or is_result:
        return _go_comp_match_tuple(node, env, expected, st, is_opt, is_result,
                                    exp_t)

    scrutinee = _expr(scrut_node, env, st)
    layout = _v3_case_layout()
    lines = ["func() %s {" % exp_t]
    # issue #1834: a scrutinee that is not a bare identifier, such as a case
    # constructed in place (`match Circle(n) { .. }`), renders to a concrete
    # composite literal. `.(type)` needs an interface operand, and the literal's
    # `{` would be read as the switch body, so bind it to an interface-typed
    # temp first, as the pure tier does (item 313).
    if isinstance(scrut_node, dict) and scrut_node.get("kind") in ("var", "name"):
        operand = scrutinee
    else:
        iface = st if (isinstance(st, str) and (
            st in _V3_TYPES or _v3_generic_variant(st, _V3_TYPES))) else next(
            (layout[a.get("pattern")][0] for a in arms
             if a.get("pattern") in layout), None)
        lines.append("\tvar _s %s = %s" % (_go_type(iface) or "any", scrutinee))
        operand = "_s"
    lines.append("\tswitch _m := %s.(type) {" % operand)
    has_wild = False
    saved_types = dict(env.var_types)
    try:
        for arm in arms:
            pattern = arm.get("pattern")
            bind = arm.get("bind")
            if pattern == "_":
                has_wild = True
                lines.append("\tdefault:")
                lines.append("\t\t_ = _m")
                lines.append("\t\treturn %s" % _expr(arm.get("body"), env, expected))
                continue
            generic = _v3_generic_variant(st, _V3_TYPES)
            adt = (generic[0] if generic is not None
                   else st if (isinstance(st, str) and st in _V3_TYPES)
                   else layout.get(pattern, (None, None))[0])
            if not adt or adt not in _V3_TYPES \
                    or _V3_TYPES[adt].get("kind") != "variant":
                raise EmitError(
                    f"cannot resolve match case {pattern!r} against scrutinee "
                    f"type {st!r} — no declared variant provides it")
            payload = _comp_arm_binding(st if generic is not None else adt, pattern)
            case_type = _v3_comp_case_type(st if generic is not None else adt,
                                           pattern)
            lines.append("\tcase %s:" % case_type)
            # `bind == "_"` is a wildcarded payload (`Case(_) => ..`): there is
            # no name to hold the value, so it is discarded exactly like an
            # unbound arm rather than assigned to and read back from a literal
            # `_` (Go: "cannot use _ as value").
            if bind and bind != "_":
                if payload is None:
                    raise EmitError(
                        f"match arm binds {bind!r} but case {pattern!r} of "
                        f"{adt} has no payload")
                env.var_types[bind] = payload
                lines.append("\t\t%s := _m.Value" % _safe_local(bind))
                lines.append("\t\t_ = %s" % _safe_local(bind))
            else:
                lines.append("\t\t_ = _m")
            lines.append("\t\treturn %s" % _expr(arm.get("body"), env, expected))
    finally:
        env.var_types = saved_types
    if not has_wild:
        lines.append("\tdefault:")
        lines.append("\t\t_ = _m")
        lines.append('\t\tpanic("unreachable: non-exhaustive match")')
    lines.append("\t}")
    lines.append("}()")
    return "\n".join(lines)


def _go_comp_match_tuple(node, env: _Env, expected, st, is_opt, is_result,
                         exp_t) -> str:
    """`match` over an Opt/Result scrutinee in a component body.

    The stc-go world carries Opt/Result as `(T, bool)` / `(T, E, bool)`
    tuples in call positions, so the scrutinee must be a multi-value call
    (a bare Opt/Result value cannot be a single Go expression)."""
    scrut_node = node.get("scrutinee")
    if scrut_node.get("kind") not in ("call", "host", "builtin"):
        raise EmitError(
            "match over an Opt/Result scrutinee on the cordis-go tier needs a "
            f"call-shaped scrutinee (Opt/Result are return-position tuples); "
            f"got a {scrut_node.get('kind')!r} scrutinee")
    arms = node.get("arms") or []
    ok_arm = next((a for a in arms if a.get("pattern") in ("Some", "Ok")), None)
    err_arm = next((a for a in arms if a.get("pattern") in ("None", "Err")), None)
    wild = next((a for a in arms if a.get("pattern") == "_"), None)
    if scrut_node.get("kind") == "builtin" \
            and scrut_node.get("method") in _GO_CHECKED_FORMS:
        # the total forms: the stc-go Result tuple, multi-value
        scrutinee = _comp_checked_expr(scrut_node, env)
    else:
        scrutinee = _expr(scrut_node, env, st)
    saved_types = dict(env.var_types)
    try:
        if is_opt:
            inner = st[4:-1]
            lines = ["func() %s {" % exp_t]
            lines.append("\t_v, _ok := %s" % scrutinee)
            if ok_arm is not None:
                bind = ok_arm.get("bind")
                lines.append("\tif _ok {")
                # `bind == "_"` (`Some(_) => ..`) has no name to hold the
                # value; discard it the same way an unbound arm does instead
                # of assigning to and reading back a literal `_`.
                if bind and bind != "_":
                    env.var_types[bind] = inner
                    lines.append("\t\t%s := _v" % _safe_local(bind))
                    lines.append("\t\t_ = %s" % _safe_local(bind))
                else:
                    lines.append("\t\t_ = _v")
                lines.append("\t\treturn %s" % _expr(ok_arm.get("body"), env, expected))
                lines.append("\t}")
            elif wild is not None:
                lines.append("\tif _ok {")
                lines.append("\t\treturn %s" % _expr(wild.get("body"), env, expected))
                lines.append("\t}")
            lines.append("\t_ = _v")
            if err_arm is not None:
                bind = err_arm.get("bind")
                if bind and bind != "_":
                    env.var_types[bind] = inner
                    lines.append("\t%s := _v; _ = %s" % (_safe_local(bind), _safe_local(bind)))
                lines.append("\treturn %s" % _expr(err_arm.get("body"), env, expected))
            elif wild is not None:
                lines.append("\treturn %s" % _expr(wild.get("body"), env, expected))
            else:
                lines.append('\tpanic("unreachable: non-exhaustive match")')
            lines.append("}()")
            return "\n".join(lines)
        ok, err = _v3_split_generic(st[7:-1])
        lines = ["func() %s {" % exp_t]
        lines.append("\t_v, _e, _ok := %s" % scrutinee)
        if ok_arm is not None:
            bind = ok_arm.get("bind")
            lines.append("\tif _ok {")
            # `bind == "_"` (`Ok(_) => ..`) has no name to hold the value;
            # discard it the same way an unbound arm does instead of
            # assigning to and reading back a literal `_`.
            if bind and bind != "_":
                env.var_types[bind] = ok
                lines.append("\t\t%s := _v" % _safe_local(bind))
                lines.append("\t\t_ = %s" % _safe_local(bind))
            else:
                lines.append("\t\t_ = _v")
            lines.append("\t\treturn %s" % _expr(ok_arm.get("body"), env, expected))
            lines.append("\t}")
        elif wild is not None:
            lines.append("\tif _ok {")
            lines.append("\t\treturn %s" % _expr(wild.get("body"), env, expected))
            lines.append("\t}")
        lines.append("\t_ = _e")
        if err_arm is not None:
            bind = err_arm.get("bind")
            if bind and bind != "_":
                env.var_types[bind] = err
                lines.append("\t%s := _e; _ = %s" % (_safe_local(bind), _safe_local(bind)))
            lines.append("\treturn %s" % _expr(err_arm.get("body"), env, expected))
        elif wild is not None:
            lines.append("\treturn %s" % _expr(wild.get("body"), env, expected))
        else:
            lines.append('\tpanic("unreachable: non-exhaustive match")')
        lines.append("}()")
        return "\n".join(lines)
    finally:
        env.var_types = saved_types


def _spawn_expr(node, env: _Env) -> str:
    """Lower an instance-parametric `spawn` acquisition to a per-target helper
    call (docs/design-v2-instances.md, phase 1).

    `spawn` is the acquisition of a `let-effect` step, so this renders the
    single Go expression the step binds to the handle. The heavy lifting —
    isolating each provided key into a FRESH LOCAL realm (a distinct
    `*stc.Realm` per spawn, so two instances of one component never collide)
    and plugging the target *template* as a CHILD FIBER of the spawner — lives
    in the emitted `revlSpawn<Target>` helper; here we just pass the spawner's
    context and the config that flowed through the spawn.
    """
    target = node.get("component")
    if not isinstance(target, str) or not target.isidentifier():
        raise EmitError("bad spawn component %r" % (target,))
    parent = env.ctx_ref()
    cfg = node.get("config") or {}
    if cfg:
        fields = ", ".join(
            "%s: %s" % (_camel(k), _expr(v, env)) for k, v in cfg.items()
        )
        return "revlSpawn%s(%s, %sConfig{%s})" % (
            _camel(target), parent, _camel(target), fields)
    return "revlSpawn%s(%s)" % (_camel(target), parent)


def _instance_get_expr(node, env: _Env) -> str:
    """Lower the instance accessor `s.<key>` (docs/design-v2-instances.md).

    `s : Instance[C]` is a name bound to a `spawn` handle — the emitted
    `*RevlSpawnHandle`, whose `Ctx()` exposes the child's own isolated context
    (the same LOCAL realm the matching `spawn` isolated the provided key into,
    a fresh `*stc.Realm` with no cross-instance sharing). Resolving `key`
    through that context yields THIS instance's provision and no other's:
    `stc.Service[<Svc>](s.Ctx(), _key<Key>)` — the exact realm-scoped read a
    `requires` uses, but against the handle's stored context rather than the
    spawner's own. `service` is the frozen inline typing result, so no
    re-derivation. The service is wrapped in an IIFE so `s.<key>.method(..)`
    (the enclosing `call`/`field` node) chains straight onto the resolved
    value; the `(svc, err)` tuple `stc.Service` returns cannot be a method
    receiver directly.

    Supervision-tree addressing holds because only the handle holder reaches
    that context: the root and any sibling (isolated into a different local
    realm) resolve a non-nil error and the zero-value service — the negative
    the scenario proves by reading the same key at the root. The frontend
    already rejected a `key` the target does not provide (a compile error,
    never lowered here)."""
    handle = _expr(node.get("target"), env)
    service = node.get("service")
    if not isinstance(service, str) or not service:
        raise EmitError("instance-get: bad frozen service type %r" % (service,))
    key = node.get("key")
    if not isinstance(key, str) or not all(
            p.isidentifier() for p in key.split(KEY_NAMESPACE_SEP)):
        raise EmitError("instance-get: bad key %r" % (key,))
    svc = _camel(service)
    return ("func() %s { _svc, _ := stc.Service[%s](%s.Ctx(), %s); return _svc }()"
            % (svc, svc, handle, _key_var(key)))


def _comp_infer(node, env: _Env):
    """Best-effort surface type of a component-body expression, else None."""
    if not isinstance(node, dict):
        return None
    k = node.get("kind")
    if k == "lit":
        v = node.get("value")
        if isinstance(v, bool):
            return "Bool"
        if isinstance(v, int):
            return "Int"
        if isinstance(v, float):
            return "Float"
        if isinstance(v, str):
            return "Str"
        return None
    if k == "int":
        return "Int"
    if k == "bool":
        return "Bool"
    if k in ("str", "format"):
        return "Str"
    if k in ("name", "var"):
        return env.var_types.get(node.get("id") or node.get("name"))
    if k == "list":
        items = node.get("items") or []
        el = _v3_list_elem([_comp_infer(it, env) for it in items], _V3_TYPES)
        return "List[%s]" % (el or "Int")
    if k == "index":
        tt = _comp_infer(node.get("target"), env)
        if isinstance(tt, str) and tt.startswith("List[") and tt.endswith("]"):
            return tt[5:-1]
        return None
    if k == "bin":
        op = node.get("op")
        if op in ("==", "===", "!=", "!==", "<", ">", "<=", ">=", "&&", "||"):
            return "Bool"
        if op == "??":
            # `Opt[T] ?? T` answers T, not the Opt. Without this arm the left
            # operand's type won (a service method's declared `Opt[Int]`), so
            # `let a = bus.maybe(x) ?? 0` declared the local as the PURE tier's
            # `RevlOpt[int64]` — a name the component package does not define —
            # and assigned an `int64` to it. The #1376 ternary refusal was
            # keeping the only document that binds a `??` in a method body away
            # from the emitter, so nothing had measured this.
            lt = _comp_infer(node.get("left"), env)
            if isinstance(lt, str) and lt.startswith("Opt[") and lt.endswith("]"):
                return lt[4:-1]
            return _comp_infer(node.get("right"), env) or lt
        # `/` is true division and Float arithmetic answers a Float
        # (docs/arithmetic.md), whatever the left operand's own type is.
        if op == "/" and node.get("operands") in ("Int", "Int32", "Float"):
            return "Float"
        if op in ("+", "-", "*", "%") and node.get("operands") == "Float":
            return "Float"
        return _comp_infer(node.get("left"), env) or _comp_infer(node.get("right"), env)
    if k == "un":
        return "Bool" if node.get("op") == "!" else _comp_infer(node.get("operand"), env)
    if k == "builtin":
        return _v3_builtin_ret_type(node.get("method"), _comp_infer(node.get("target"), env))
    if k == "maplit":
        # `Map.empty()` — the empty literal carries its pin when the author's
        # annotation supplied one (roadmap 76b); otherwise it stays unknown.
        return node.get("expected")
    if k == "record":
        # record literal -> the declared record type whose field set matches
        try:
            return _v3_record_type_for_fields(
                [f[0] for f in node.get("fields") or []])
        except EmitError:
            return None
    if k == "adt":
        # construction -> the ADT type the checker froze onto the node (e.g.
        # `Result[Any, Any]` for Ok/Err, `Found` for a user case)
        t = node.get("type") or _v3_case_layout().get(
            node.get("case"), (None, None))[0]
        if t in _V3_TYPES:
            # a generic variant's instantiation, from its payload (#2471)
            t = _v3_comp_applied(t, node.get("case"), None,
                                 node.get("args") or [], env)[0]
        return t
    if k == "fn":
        # a call to a top-level `fn` (or extern) by name: its declared return
        # type, off the per-emit registry. Without this a `firsts(xs).length()`
        # could not tell a Str receiver from a List one and picked the List
        # helper, so `revlListLen` was handed a string (issue #1321).
        return _FN_RET.get(node.get("name"))
    if k == "call":
        # a call on a REQUIRED service (`gate.begin_turn(sid)`): the declared
        # return type off the document's service table. The `fn` arm above does
        # the same for a top-level fn; without this one a Str-returning service
        # method answered None and `begin_turn(x) + ":"` picked the List
        # concat helper over the Str one (issue #1356).
        target = node.get("target") or {}
        if target.get("kind") == "req":
            service = _REQ_SERVICE.get(target.get("name"))
            methods = (_SERVICES.get(service) or {}).get("methods") or {}
            return (methods.get(node.get("method")) or {}).get("returns")
        return None
    if k == "config":
        # a config field read: its declared surface type. Without this
        # `config.label.length` could not tell a Str field from a List one and
        # lowered to `revlListLen` on a string (issue #1356).
        return _CONFIG_TYPES.get(node.get("field"))
    if k == "match":
        # a match's value is one of its arms', never its scrutinee's (issue
        # #1834): the first arm whose body infers a type, with the arm's binding
        # in scope, the way `_go_comp_match` picks its result type
        return _comp_infer_match(node, env)
    if k == "field":
        tt = _comp_infer(node.get("target"), env)
        if isinstance(tt, str) and tt in _V3_TYPES \
                and _V3_TYPES[tt].get("kind") == "record":
            return (_V3_TYPES[tt].get("fields") or {}).get(node.get("name"))
        return None
    if k == "record_update":
        # a copy of the base keeps its type
        return _comp_infer(node.get("base"), env)
    return None


# The checked Int -> Int32 narrow (docs/arithmetic.md), as a component-path
# preamble. `_emit_v3_go` and `_emit_v3_combined` write the same function out
# of their own assembly off `ctx.needs_overflow32`; a document that is only a
# component has no such ctx, so the text lives here for that path.
_V3_OVERFLOW32_HELPER = """func revlToI32(v int64) int32 {
	if v < -2147483648 || v > 2147483647 {
		panic("revl: Int32 overflow")
	}
	return int32(v)
}
"""

# The trapping Int32 `+ - *` that narrow through `revlToI32`, for the same
# component-only path (issue #2262). The typed-core assemblies write the same
# three lines off `ctx.needs_overflow32`.
_V3_ARITH32_HELPER = (
    "func revlAddI32(a, b int32) int32 { return revlToI32(int64(a) + int64(b)) }\n"
    "func revlSubI32(a, b int32) int32 { return revlToI32(int64(a) - int64(b)) }\n"
    "func revlMulI32(a, b int32) int32 { return revlToI32(int64(a) * int64(b)) }")

# `/` is true division (docs/arithmetic.md). A function, not an expression: Go
# rejects a *constant* `1.0 / 0.0` at compile time, where IEEE defines +Inf.
_REVL_DIV_HELPER = "func revlDiv(a, b float64) float64 { return a / b }"

# The trapping `+ - *` on Int (docs/arithmetic.md), as a preamble. The pure
# typed-core renderer writes this out of its own assembly off
# `ctx.needs_overflow`; the component method renderer writes into an `_Env`,
# not into that ctx, so the text lives here for both. `revlMul` names
# Int.MIN * -1 explicitly: `p/b != a` cannot see it, because Go DEFINES
# `Int.MIN / -1` as Int.MIN (spec, "Integer operators") rather than trapping,
# so the readback equals `a` and the check passes. Every other tier traps on
# that product; go returned Int.MIN silently.
_V3_OVERFLOW_HELPER = """func revlAdd(a, b int64) int64 {
	s := a + b
	if (a > 0 && b > 0 && s < 0) || (a < 0 && b < 0 && s >= 0) {
		panic("revl: Int overflow")
	}
	return s
}

func revlSub(a, b int64) int64 {
	d := a - b
	if (b < 0 && d < a) || (b > 0 && d > a) {
		panic("revl: Int overflow")
	}
	return d
}

func revlMul(a, b int64) int64 {
	if a == 0 || b == 0 {
		return 0
	}
	if a == (-9223372036854775807 - 1) && b == -1 {
		panic("revl: Int overflow")
	}
	p := a * b
	if p/b != a {
		panic("revl: Int overflow")
	}
	return p
}"""


# stdlib helpers referenced by component method bodies live in the shared v3
# preamble; using any one flags the preamble + its imports into the module.
_COMP_NEEDS_STDLIB = False
# Map value helpers (revlMapSet/Get/Has) referenced by component bodies:
# flags _V3_MAP_PREAMBLE (+ the Opt preamble its Get answers into).
_COMP_NEEDS_MAP = False
# Str.to_int (revlParseInt) referenced by a component body: flags the Opt
# preamble (the helper's return type) plus the helper itself.
_COMP_NEEDS_PARSE_INT = False
# `Int.to_str` / an interpolated Int in a component body renders through
# strconv.FormatInt rather than fmt.Sprintf("%d") (item 434 (f)): flags the
# `strconv` import, which this tier does not otherwise always carry.
_COMP_NEEDS_STRCONV = False
# `Int.to_int32` in a component body (docs/arithmetic.md): flags the checked
# narrow helper `revlToI32`. The pure typed-core path already emits it off
# `ctx.needs_overflow32`; a method body reaches the same helper through this
# flag, so a component-only document carries it too (issue #1347).
_COMP_NEEDS_OVERFLOW32 = False
# Trapping `+ - *` on Int32 in a component body: flags the checked
# `revlAddI32`/`revlSubI32`/`revlMulI32` (and, through
# `_COMP_NEEDS_OVERFLOW32`, the `revlToI32` they narrow with). Kept apart from
# the narrow flag so a body that only calls `.to_int32()` emits as before
# (issue #2262).
_COMP_NEEDS_ARITH32 = False
# Trapping `+ - *` on Int referenced by a component body: flags the checked
# helpers `revlAdd`/`revlSub`/`revlMul`. The method renderer reaches them
# through `_Env`, not through the typed-core ctx the prelude reads, so without
# this flag a method body emitted the call and no definition: Go reported
# `undefined: revlSub` (issue #2198).
_COMP_NEEDS_OVERFLOW = False
# A true division `/` in a component body: flags `revlDiv`, the runtime float
# division the pure typed-core path emits off `ctx.needs_float_div`. A Float
# `%` flags the `math` import for `math.Mod` the same way (issue #2198).
_COMP_NEEDS_FLOAT_DIV = False
_COMP_NEEDS_FLOAT_REM = False
# A structural `==`/`!=` in a component body: flags `revlEq` and the
# `reflect` import, as `ctx.needs_reflect` does on the typed-core path.
_COMP_NEEDS_EQ = False
# A `timer` step (item 57) in a component body: flags the clock coeffect +
# timer scheduler preamble (_TIMER_PREAMBLE). Timers lower to a revertible
# schedule whose inverse is cancellation, wired into the same effect ledger.
_COMP_NEEDS_TIMER = False
# Per-emit counter for unique timer local names (`_revlTimer1`, `_revlTimer2`).
_TIMER_COUNTER = 0
# item 130 Slice 4: per-emit counter for unique `every … in` loop-item local
# names (`_revlStreamItem1`, `_revlStreamErr1`), so two iterations in one
# component body do not collide.
_STREAM_ITER_COUNTER = 0
# item 130 Slice 3: a `subscribe` bracket (or any `Stream.*` host verb) in a
# component body flags the stream host runtime (`_STREAM_PREAMBLE`) — the
# cancel-channel `select` this tier's `next` parks on. A document that uses no
# stream leaves it False and emits byte-identically to before.
_COMP_NEEDS_STREAM = False

# item 130 Slice 5: a typed-event handler (`on <Event> as e in sub`) additionally
# pulls in the `EventContract` half of the stream runtime (`_STREAM_EVENT_PREAMBLE`)
# — the derived-schema validator and the bounded dedup window — and needs
# `encoding/json` to decode the delivered item against that schema. A stream
# program with no `on … as` handler leaves it False, so a plain `every … in`
# emits byte-identically to before (no event preamble, no json import).
_COMP_NEEDS_STREAM_EVENT = False

# item 130 §8: a `policy block drain <t>` subscription additionally pulls in the
# drain-window preamble (`_STREAM_DRAIN_PREAMBLE`), which installs the arming
# hook the stream runtime calls, and the CLOCK COEFFECT the window fires on
# (`_COMP_NEEDS_TIMER`). A subscription with no declared window never arms a
# timer — its resume is eager — so a window-free stream program keeps the exact
# preamble it emitted before, with no scheduler in it.
_COMP_NEEDS_STREAM_DRAIN = False


def _flag_stream() -> None:
    """Pull the stream host runtime into this module's preamble (item 130)."""
    global _COMP_NEEDS_STREAM
    _COMP_NEEDS_STREAM = True


def _flag_stream_drain() -> None:
    """Pull in the drain window and the clock coeffect it fires on (§8).

    The window is a REVERTIBLE SCHEDULE like any other timer — armed when the
    provider pauses, cancelled by the bracket inverse — so it rides this tier's
    existing `revlScheduleAfter`/`RevlClockAdvance` scheduler rather than a
    clock of its own. That is what makes the resume a deterministic timeline
    step here, exactly as it is on the py reference."""
    global _COMP_NEEDS_STREAM, _COMP_NEEDS_STREAM_DRAIN, _COMP_NEEDS_TIMER
    _COMP_NEEDS_STREAM = True
    _COMP_NEEDS_STREAM_DRAIN = True
    _COMP_NEEDS_TIMER = True


def _flag_stream_event() -> None:
    """Pull the typed-event contract runtime in too (item 130 Slice 5)."""
    global _COMP_NEEDS_STREAM, _COMP_NEEDS_STREAM_EVENT
    _COMP_NEEDS_STREAM = True
    _COMP_NEEDS_STREAM_EVENT = True

# item 243/247 (docs/design/teardown-contract.md): witnessed externs by name,
# so a component step's acquisition can be recognised as a `transactional`
# entry and register its DECLARED inverse (not a site-spelled one) into the
# per-activation frame. Absent/empty for every document that declares no
# `witnessed` extern, so their emission stays byte-identical. Rebuilt per
# `emit()` call (mirrors `_V3_TYPES`).
_WITNESSED_EXTERNS: dict = {}
# item 254 (issue #1592): emission externs that DECLARE their own `compensate`,
# by name. Every `emit` of one registers that compensation, at whatever site the
# emit sits. Empty for a document with no such extern, so its emission stays
# byte-identical. Rebuilt per `emit()` call, beside `_WITNESSED_EXTERNS`.
_COMPENSATED_EXTERNS: dict = {}
# Whether the document needs the `RevlFrame` teardown accumulator preamble
# (any component uses a witnessed effect or an `emit ... compensate ...`).
# Flags `_TEARDOWN_PREAMBLE` + the `time`/`os`/`strconv` imports into the
# module; a document that uses neither stays byte-identical to before.
_COMP_NEEDS_TEARDOWN = False
# item 318: whether some provide-METHOD body registers a witnessed effect into
# its component's activation frame (the per-tool-call H1 seam). When set, the
# extended teardown preamble is emitted (the `deferred`/`aborting` frame state,
# the `Abort`/`registerMethodWitnessed` methods, the frame registry). A document
# with only activation-body witnessed effects / compensations leaves this False
# and emits the base preamble byte-identically.
_COMP_NEEDS_METHOD_WITNESSED = False
# issue #1592: whether some provide method calls an extern that declares its
# own `compensate` in a value position, so `revlDeclared` is emitted.
_COMP_NEEDS_DECLARED = False
# issue #2009: whether some component emits an `effect ... undo ...` bracket, so
# its Apply carries a `revlJournalFrame` and the lifecycle tests must reset the
# package-global journal between scenarios (and assert it empty at
# `assert no_residue`). A document with no bracket stays byte-identical.
_COMP_NEEDS_JOURNAL = False
# issue #1369 (item 522 slice 3): the document's computer-use externs, by name,
# and its provide methods that run in a UI scope, keyed by the identity of the
# method dict (see `_set_ui_facts`). `_COMP_NEEDS_UI` emits the scope runtime
# (`_REVL_UI_TRANSACTION`). A document with no computer-use extern leaves all
# three empty and emits byte-identically.
_UI_EXTERNS: dict = {}
_UI_METHOD_SCOPES: dict = {}
_COMP_NEEDS_UI = False
# Per-emit counter for unique witnessed-step local names (`_revlWit1`, …).
_WITNESSED_COUNTER = 0
# item 322 Slice 1: record mode. When True, a witnessed transactional step also
# writes a durable discharge-descriptor to the go WAL sink (revlRecordTransactional)
# and the recording preamble is emitted. Default False -> byte-identical output.
_RECORD_MODE = False


def _comp_builtin(method, recv_surface, target, args):
    """Map a `.length()/.push()/…` stdlib call to a revl* helper (Go)."""
    global _COMP_NEEDS_STDLIB
    _COMP_NEEDS_STDLIB = True
    is_str = (recv_surface == "Str")
    if method == "length":
        return ("revlStrLen(%s)" if is_str else "revlListLen(%s)") % target
    if method == "push":
        return "revlListPush(%s, %s)" % (target, args[0])
    if method == "concat":
        return (("revlStrConcat(%s, %s)" if is_str else "revlListConcat(%s, %s)")
                % (target, args[0]))
    if method == "slice":
        return (("revlStrSlice(%s, %s, %s)" if is_str else "revlListSlice(%s, %s, %s)")
                % (target, args[0], args[1]))
    if method == "indexOf":
        return (("revlStrIndexOf(%s, %s)" if is_str else "revlListIndexOf(%s, %s)")
                % (target, args[0]))
    if method == "split":
        return "revlStrSplit(%s, %s)" % (target, args[0])
    if method == "join":
        return "revlJoin(%s, %s)" % (target, args[0])
    if method == "repeat":
        return "revlStrRepeat(%s, %s)" % (target, args[0])
    if method == "charAt":
        return "revlStrCharAt(%s, %s)" % (target, args[0])
    if method == "charCodeAt":
        return "revlStrCharCodeAt(%s, %s)" % (target, args[0])
    # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
    # the Unicode scalar at code-point index i, via the same rune-indexed
    # helper as charCodeAt.
    if method == "codepoint_at":
        return "revlStrCharCodeAt(%s, %s)" % (target, args[0])
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char): a one-code-point Str for a Unicode scalar value, "" for
    # anything else. `string(rune(n))` would hand back U+FFFD for a surrogate
    # or an out-of-range value, so the range is checked first.
    if method == "to_char":
        return "%s(%s)" % (_GO_TO_CHAR, target)
    if method in _GO_CHAR_CLASS:
        return _go_char_class(method, target)
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith).
    if method == "startsWith":
        return "strings.HasPrefix(%s, %s)" % (target, args[0])
    if method == "endsWith":
        return "strings.HasSuffix(%s, %s)" % (target, args[0])
    # Int/Int32 width conversions (docs/arithmetic.md): Int32 widen is the
    # identity int64; Str.to_int (FR-9) parses to the sealed RevlOpt.
    if method == "to_int":
        if is_str:
            global _COMP_NEEDS_PARSE_INT
            _COMP_NEEDS_PARSE_INT = True
            return "revlParseInt(%s)" % (target,)
        return "int64(%s)" % (target,)
    # The narrow half of the same pair. It was missing here while the pure
    # typed-core path had it (`revlToI32`, the checked narrow that panics out
    # of range), so a method body calling `.to_int32()` hit the unknown-method
    # fall-through and the conformance matrix read that as a go tier limit.
    # It is not one: the helper exists, the checker admits the call, and the
    # widen beside it was already lowered (issue #1347).
    if method == "to_int32":
        global _COMP_NEEDS_OVERFLOW32
        _COMP_NEEDS_OVERFLOW32 = True
        return "revlToI32(%s)" % (target,)
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): strconv.FormatInt
    # base 10 is exact decimal for an int64 and takes the int64 directly, where
    # fmt.Sprintf("%d", x) boxes it into an `any` first (item 434 (f)).
    if method == "to_str":
        global _COMP_NEEDS_STRCONV
        _COMP_NEEDS_STRCONV = True
        if recv_surface == "Float":
            # A Float renders with the same shortest-round-trip digits the
            # component tier already uses for a `${aFloat}` interpolation (which
            # lowers to `fmt.Sprintf("%v", x)`, and `%v` on a float64 IS
            # `strconv.FormatFloat(x, 'g', -1, 64)`) — so `x.to_str()` and `${x}`
            # agree on this tier. FormatInt would not compile on a float64.
            return "strconv.FormatFloat(%s, 'g', -1, 64)" % target
        if recv_surface == "Int32":
            # issue #1356: an `Int32` receiver is a Go `int32`, which
            # FormatInt's int64 parameter does not accept. The pure v3
            # renderer has widened it since item 434 (f); this one never did,
            # and `_go_widen_int` cannot see it: that helper widens the
            # ir_version 1/2 `int` and answers an already-int64 Int unchanged.
            return "strconv.FormatInt(int64(%s), 10)" % target
        return "strconv.FormatInt(%s, 10)" % _go_widen_int(target)
    # The Map value type (docs/stdlib-2.0.md §Map): the same helpers the v3
    # tier uses; they live in _V3_MAP_PREAMBLE, pulled in by
    # _COMP_NEEDS_MAP at module assembly.
    global _COMP_NEEDS_MAP
    if method == "set":
        _COMP_NEEDS_MAP = True
        return "revlMapSet(%s, %s, %s)" % (target, args[0], args[1])
    if method == "lookup":
        _COMP_NEEDS_MAP = True
        return "revlMapGet(%s, %s)" % (target, args[0])
    if method == "has":
        _COMP_NEEDS_MAP = True
        return "revlMapHas(%s, %s)" % (target, args[0])
    # The iteration/remove step (docs/stdlib-2.0.md §Map): the same helpers,
    # in _V3_MAP_PREAMBLE. revlMapKeys sorts a copy of the key set into
    # canonical (UTF-8 byte) order — go's range order is randomized.
    if method == "size":
        _COMP_NEEDS_MAP = True
        return "int64(len(%s))" % target
    if method == "keys":
        _COMP_NEEDS_MAP = True
        return "revlMapKeys(%s)" % (target,)
    if method == "remove":
        _COMP_NEEDS_MAP = True
        return "revlMapRemove(%s, %s)" % (target, args[0])
    if method in _GO_CHECKED_FORMS:
        # The total forms answer a Result, which the stc-go world carries as a
        # (T, E, bool) tuple — only valid in the two positions that accept a
        # multi-value expression: a `match` scrutinee and a `return` against a
        # Result-typed method. A bare value use would emit Go that cannot
        # compile, so it is refused here with the way out named (mirrors the
        # Opt tuple convention on this tier).
        raise EmitError(
            f"{method} is only lowerable on the cordis-go tier as a `match` "
            f"scrutinee or in a Result-returning `return` (Result is a "
            f"return-position tuple here)")
    raise EmitError("unknown stdlib method: %r" % (method,))


def _comp_checked_expr(node, env: _Env) -> str:
    """The total forms (docs/arithmetic.md) as the stc-go tier's Result tuple
    `(T, E, bool)`: an immediately-applied func literal that evaluates each
    operand once, returns `(0, reason, false)` on the fault (an overflow for
    `checked_add/sub/mul`, a zero divisor or the one overflowing quotient for
    the division forms), else the value. Only valid where a multi-value
    expression is: a `match` scrutinee or a Result-returning `return`."""
    method = node.get("method")
    target = _expr(node.get("target"), env)
    args = [_expr(a, env) for a in node.get("args") or []]
    if len(args) != 1:
        raise EmitError(f"{method} takes exactly one argument")
    if method in _GO_CHECKED_ARITH:
        return _comp_checked_arith_expr(method, target, args[0])
    if method != "checked_div_trunc":
        # revlDivFloor / revlDivEuclid / revlMod live in the pure-tier
        # int-arith preamble, which the stc-go component path does not emit —
        # a named tier limit rather than a reference to an undefined helper.
        raise EmitError(
            f"{method} is not lowerable in the stc-go component world yet "
            f"(the int-arith helpers are pure-tier only); use "
            f"`checked_div_trunc` here")
    quotient = "_a / _b"
    return (
        "func() (int64, string, bool) { "
        f"var _a, _b int64; _a, _b = {target}, {args[0]}; "
        f'if _b == 0 {{ return 0, "{_GO_DIV_ZERO_MSG}", false }}; '
        "if _a == (-9223372036854775807 - 1) && _b == -1 "
        f'{{ return 0, "{_GO_INT_OVERFLOW_MSG}", false }}; '
        f"return ({quotient}), \"\", true }}()"
    )


def _comp_checked_arith_expr(method: str, target: str, arg: str) -> str:
    """The total arithmetic forms as the stc-go tier's `(T, E, bool)` tuple.
    The overflow tests are the ones the trapping `revlAdd/revlSub/revlMul`
    helpers use, with the fault carried out as the third tuple value instead
    of a panic. `checked_mul` names `Int.MIN * -1` explicitly: Go defines
    `Int.MIN / -1` as `Int.MIN`, so the readback check cannot see that
    product (docs/arithmetic.md)."""
    if method == "checked_add":
        body = ("_r := _a + _b; "
                "if (_a > 0 && _b > 0 && _r < 0) || "
                "(_a < 0 && _b < 0 && _r >= 0) "
                '{ return 0, "revl: Int overflow", false }; '
                'return _r, "", true')
    elif method == "checked_sub":
        body = ("_r := _a - _b; "
                "if (_b < 0 && _r < _a) || (_b > 0 && _r > _a) "
                '{ return 0, "revl: Int overflow", false }; '
                'return _r, "", true')
    else:
        body = ('if _a == 0 || _b == 0 { return 0, "", true }; '
                "if (_a == (-9223372036854775807 - 1) && _b == -1) || "
                "(_a == -1 && _b == (-9223372036854775807 - 1)) "
                '{ return 0, "revl: Int overflow", false }; '
                "_r := _a * _b; "
                "if _r/_b != _a "
                '{ return 0, "revl: Int overflow", false }; '
                'return _r, "", true')
    return (
        "func() (int64, string, bool) { "
        f"var _a, _b int64; _a, _b = {target}, {arg}; "
        f"{body} }}()"
    )


def _format(template: str, args: list[str], arg_types: list | None = None) -> str:
    """revl format template with $0,$1 placeholders -> a Go `string` expression.

    `fmt.Sprintf` with `%v` takes `...any`, so every substituted operand is
    boxed into an interface (item 434 (f)). Where each operand's surface type
    is known the template instead renders as a `+` chain of `string`-typed
    pieces: one allocation for the result and no boxing. `%v` remains the
    fallback for an operand whose type could not be inferred.
    """
    types = list(arg_types or [])
    out: list[str] = []          # the fmt.Sprintf template
    pieces: list[str] = []       # `string`-typed operands of the `+` chain
    text: list[str] = []         # literal run pending flush into `pieces`
    used = 0
    typed = True
    wants_strconv = False

    def flush_text() -> None:
        if text:
            pieces.append(_go_string("".join(text)))
            text.clear()

    i = 0
    while i < len(template):
        c = template[i]
        if c == "$" and i + 1 < len(template) and template[i + 1].isdigit():
            j = i + 1
            while j < len(template) and template[j].isdigit():
                j += 1
            out.append("%v")
            # The k-th placeholder takes the k-th argument, which is the
            # mapping this function has always used (the index digits are not
            # read); keep it so nothing but the boxing changes.
            arg = args[used] if used < len(args) else None
            at = types[used] if used < len(types) else None
            used += 1
            i = j
            if arg is None:
                typed = False
                continue
            flush_text()
            if at == "Str":
                pieces.append(arg)
            elif at in ("Int", "Int32"):
                wants_strconv = True
                inner = _go_widen_int(arg) if at == "Int" else "int64(%s)" % arg
                pieces.append("strconv.FormatInt(%s, 10)" % inner)
            elif at == "Bool":
                wants_strconv = True
                pieces.append("strconv.FormatBool(%s)" % arg)
            else:
                typed = False
            continue
        if c == "%":
            out.append("%%")
        else:
            out.append(c)
        text.append(c)
        i += 1
    flush_text()
    fmt_str = _go_string("".join(out))
    if not args:
        return "fmt.Sprintf(%s)" % fmt_str
    if typed and used == len(args):
        if wants_strconv:
            global _COMP_NEEDS_STRCONV
            _COMP_NEEDS_STRCONV = True
        if len(pieces) == 1:
            return pieces[0]
        return "(%s)" % " + ".join(pieces)
    return "fmt.Sprintf(%s, %s)" % (fmt_str, ", ".join(args))


def _go_string(s: str) -> str:
    """A Go double-quoted string literal, escaped *from code points*.

    The IR stores a `Str` literal as Unicode scalar values (docs/strings.md).
    Go source is UTF-8: a BMP scalar spells as `\\uXXXX` (4 hex) and an astral
    scalar as `\\UXXXXXXXX` (8 hex). `json.dumps` instead emits the astral
    scalar as a UTF-16 surrogate pair (`\\ud83d\\ude00`), which Go rejects as an
    invalid Unicode code point — the reason astral literals used to fail to
    compile here. ASCII and BMP non-ASCII stay byte-identical to the old
    `json.dumps` output (printable ASCII verbatim; `\\uXXXX` for `é` etc.), so
    only astral literals change and v1 goldens stay frozen.
    """
    s = str(s)
    out = ['"']
    for ch in s:
        cp = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif 0x20 <= cp <= 0x7E:
            out.append(ch)
        elif cp <= 0xFFFF:
            out.append("\\u%04x" % cp)
        else:
            out.append("\\U%08x" % cp)
    out.append('"')
    return "".join(out)


# --------------------------------------------------------------------------
# services
# --------------------------------------------------------------------------

def _emit_services(services: dict) -> list[str]:
    out = []
    for sname, sdef in services.items():
        out.append("// service %s" % sname)
        out.append("type %s interface {" % _camel(sname))
        for mname, m in sdef.get("methods", {}).items():
            params = ", ".join(
                "%s %s" % (_safe_local(p["name"]), _go_type(p["type"]))
                for p in m.get("params", [])
            )
            ret = _go_return(m.get("returns"))
            if m.get("idempotent"):
                # delivery semantics (item 44): safe to re-deliver, so the
                # runtime may auto-retry a transient failure of this emission
                out.append("\t// idempotent: the runtime may auto-retry a transient failure")
            sig = "\t%s(%s)" % (_camel(mname), params)
            if ret:
                sig += " " + ret
            out.append(sig)
        out.append("}")
        out.append("")
    return out


# --------------------------------------------------------------------------
# provide-impl methods
# --------------------------------------------------------------------------

def _collect_refs(body, binds_out, reqs_out):
    """Walk a step/expr tree, recording referenced binds/reqs (best effort;
    over-capture is harmless)."""
    if isinstance(body, dict):
        k = body.get("kind")
        if k == "req":
            reqs_out.add(body["name"])
        if body.get("step") is not None or k is not None:
            for v in body.values():
                _collect_refs(v, binds_out, reqs_out)
    elif isinstance(body, list):
        for x in body:
            _collect_refs(x, binds_out, reqs_out)


def _method_returns_value(m) -> bool:
    return bool(m.get("params") is not None) and _go_return(_method_ret(m)) != ""


def _method_ret(m):
    # provide-block method params are names only; the return type comes from
    # the service declaration, resolved by the caller.
    return m.get("_ret")


def _emit_provide_impl(comp_name, prov_name, service_name, methods, services,
                       binds, reqs, has_config, out):
    """Emit the impl struct + methods for one `provide` block."""
    struct = "%s_%s" % (comp_name, _host_key(prov_name))
    svc = services.get(service_name, {})
    svc_methods = svc.get("methods", {})

    # item 318 / item-247 method-body remainder: a provide block whose method
    # registers a per-tool-call frame entry — a witnessed effect
    # (`registerMethodWitnessed`) or an `emit ... compensate ...`
    # (`registerMethodCompensation`) — holds the enclosing component's activation
    # frame so that entry can be parked on it. Only such a block gains the field,
    # so every other provide impl stays byte-identical.
    has_method_frame = any(
        _method_body_has_witnessed(m.get("body"))
        or _method_body_has_compensate(m.get("body"))
        or _ui_method_scope(m) is not None
        for m in methods)

    # issue #2009: a provide method carrying an `effect ... undo ...` bracket
    # arms the component's host-map write journal, so it needs the journal frame
    # too. Only such a block gains the field, so every other impl stays
    # byte-identical.
    has_method_bracket = any(_steps_have_bracket(m.get("body")) for m in methods)

    # struct fields: ctx + config + every bind + every req (over-capture ok).
    out.append("type %s struct {" % struct)
    out.append("\tctx *stc.Context")
    if has_method_frame:
        out.append("\trevlFrame *RevlFrame")
    if has_method_bracket:
        out.append("\trevlJournal *revlJournalFrame")
    if has_config:
        out.append("\tcfg %sConfig" % _camel(comp_name))
    for b in binds:
        out.append("\t%s %s%s" % (_bind_field(b), _bind_star(b), _host_of_bind(b)))
    for r in reqs:
        out.append("\t%s %s" % (_req_field(r), _camel(_service_of_req(r, services, reqs_map=None))))
    out.append("}")
    out.append("")

    for m in methods:
        mname = m["name"]
        decl = svc_methods.get(mname, {})
        params_decl = decl.get("params", [])
        ret = _go_return(decl.get("returns"))
        # map param names to declared types
        ptypes = {p["name"]: p["type"] for p in params_decl}
        go_params = ", ".join(
            "%s %s" % (_safe_local(pn), _go_type(ptypes.get(pn, "any")))
            for pn in m.get("params", [])
        )
        sig = "func (%s *%s) %s(%s)" % (_METHOD_RECEIVER, struct,
                                        _camel(mname), go_params)
        if ret:
            sig += " " + ret
        sig += " {"
        out.append(sig)
        # item 421 F6: a parameter the service declared `Secret[T]` is a declared
        # DISCLOSURE RECEIVER. `taint.py` strips the qualifier before lowering,
        # so `params[i]["secret"]` is the only surviving record that this
        # position is confidential — the same stamp the py and ts emitters read.
        # Registering the value at the head of the receiver is what lets
        # `hostRecord` scrub it out of the host trace when the body goes on to
        # use it as a `pool.query` sql or a stream item. Emitted ONLY for a
        # method that actually declares one.
        secret_params = [
            _safe_local(p["name"]) for p in params_decl
            if isinstance(p, dict) and p.get("secret")
            and p.get("name") in (m.get("params") or [])
        ]
        if secret_params:
            out.append("\trevlMarkSecret(%s)" % ", ".join(secret_params))
        env = _Env(binds, reqs, _config_fields_flag(has_config),
                   params=m.get("params", []), receiver=_METHOD_RECEIVER)
        if has_method_frame:
            env.declared_frame = "%s.revlFrame" % _METHOD_RECEIVER
        _open_ui_scope(m, env, out)
        for pn in m.get("params", []):
            env.var_types[pn] = ptypes.get(pn)
        env.flow_hints = _method_flow_hints(m.get("body", []),
                                            decl.get("returns"), env)
        env.method_body = m.get("body", [])
        _emit_method_body(m.get("body", []), env, out, 1,
                          ret_surface=decl.get("returns"))
        out.append("}")
        out.append("")


def _open_ui_scope(method, env, out) -> None:
    """Open the UI scope a provide method runs in, if any (issue #1369): the
    UI transaction unit (`settles` true) or a call scope. The deferred `exit`
    settles a failed unit and flushes everything else onto the frame."""
    scope = _ui_method_scope(method)
    if scope is None:
        return
    global _COMP_NEEDS_UI, _COMP_NEEDS_TEARDOWN, _COMP_NEEDS_METHOD_WITNESSED
    _COMP_NEEDS_UI = True
    _COMP_NEEDS_TEARDOWN = True
    _COMP_NEEDS_METHOD_WITNESSED = True
    name, settles = scope
    env.ui_scope = "_revlUi"
    out.append("\t_revlUi := %s.revlFrame.uiScope(%s, %s)"
               % (_METHOD_RECEIVER, _go_string(name), "true" if settles else "false"))
    out.append("\tdefer _revlUi.exit()")


def _emit_go_router_struct(cname, key, service_name, route, services, out):
    """item 173: the emitted realization of a routed require on cordis-go,
    mirroring src/revl/run.py::_Router and the rust `_emit_router_struct`.

    A per-(component, key) struct implementing the required service interface.
    It holds no worker handle — every method re-resolves the live per-realm
    handle off the strict, single-realm liveness-checked read the stc-go fork
    adds (`stc.ServiceInRealm[Svc](ctx, key, _revlRealm(realm))`, which returns
    ok=false for a realm with no ACTIVE provider and — unlike plain resolve —
    never falls back up the realm chain to the router's own root provision). So
    a withdrawn worker realm drops out of the live set and its calls go to the
    survivors — reactive failover from the emitted body. The struct is wired as
    the component's handle for the routed key, so a provide-method's
    `<key>.<op>(..)` forwards straight through it (G2: one provider downstream).
    """
    struct = "revlRouter%s%s" % (cname, _key_ident(key))
    ctor = "newRevlRouter%s%s" % (cname, _key_ident(key))
    svc = _camel(service_name)
    realms = list(route.get("realms") or [])
    strategy = route.get("strategy") or "round_robin"
    realm_lits = ", ".join(_go_string(r) for r in realms)
    realm_fn = _realm_helper_name()
    methods = (services.get(service_name, {}) or {}).get("methods", {}) or {}

    out.append("type %s struct {" % struct)
    out.append("\tctx      *stc.Context")
    out.append("\tkey      stc.Key")
    out.append("\trealms   []string")
    out.append("\tstrategy string")
    out.append("\tmu       sync.Mutex")
    out.append("\tcursor   int")
    out.append("\tserved   map[string]uint64")
    out.append("}")
    out.append("")
    out.append("func %s(ctx *stc.Context) *%s {" % (ctor, struct))
    out.append("\treturn &%s{" % struct)
    out.append("\t\tctx:      ctx,")
    out.append("\t\tkey:      %s," % _key_var(key))
    out.append("\t\trealms:   []string{%s}," % realm_lits)
    out.append("\t\tstrategy: %s," % _go_string(strategy))
    out.append("\t\tserved:   map[string]uint64{},")
    out.append("\t}")
    out.append("}")
    out.append("")
    # live: strict per-realm resolution; a withdrawn realm is simply absent.
    out.append(f"func (r *{struct}) _revlLive() ([]string, map[string]{svc}) {{")
    out.append("\tlabels := []string{}")
    out.append(f"\thandles := map[string]{svc}{{}}")
    out.append("\tfor _, realm := range r.realms {")
    out.append(f"\t\tif h, ok := stc.ServiceInRealm[{svc}](r.ctx, r.key, {realm_fn}(realm)); ok {{")
    out.append("\t\t\tlabels = append(labels, realm)")
    out.append("\t\t\thandles[realm] = h")
    out.append("\t\t}")
    out.append("\t}")
    out.append("\treturn labels, handles")
    out.append("}")
    out.append("")
    # select: strategy over the live set, re-checked every call (failover).
    out.append(f"func (r *{struct}) _revlSelect() {svc} {{")
    out.append("\tlabels, handles := r._revlLive()")
    out.append("\tif len(labels) == 0 {")
    out.append("\t\tpanic(fmt.Sprintf(\"revl: router for %s has no live worker "
               "(realms %v all withdrawn)\", r.key, r.realms))")
    out.append("\t}")
    out.append("\tr.mu.Lock()")
    out.append("\tdefer r.mu.Unlock()")
    out.append("\tif r.strategy == \"least_loaded\" {")
    out.append("\t\tbest := labels[0]")
    out.append("\t\tfor _, l := range labels[1:] {")
    out.append("\t\t\tif r.served[l] < r.served[best] {")
    out.append("\t\t\t\tbest = l")
    out.append("\t\t\t}")
    out.append("\t\t}")
    out.append("\t\tr.served[best]++")
    out.append("\t\treturn handles[best]")
    out.append("\t}")
    out.append("\tn := len(r.realms)")
    out.append("\tfor off := 0; off < n; off++ {")
    out.append("\t\tcand := r.realms[(r.cursor+off)%n]")
    out.append("\t\tif h, ok := handles[cand]; ok {")
    out.append("\t\t\tr.cursor = (r.cursor + off + 1) % n")
    out.append("\t\t\tr.served[cand]++")
    out.append("\t\t\treturn h")
    out.append("\t\t}")
    out.append("\t}")
    out.append("\tpanic(\"revl: router selection unreachable\")")
    out.append("}")
    out.append("")
    # the service interface, forwarding each op through a fresh selection.
    for mname, decl in methods.items():
        params_decl = decl.get("params", []) or []
        ret = _go_return(decl.get("returns"))
        go_params = ", ".join("%s %s" % (_safe_local(p["name"]), _go_type(p["type"]))
                              for p in params_decl)
        sig = "func (r *%s) %s(%s)" % (struct, _camel(mname), go_params)
        if ret:
            sig += " " + ret
        out.append(sig + " {")
        args = ", ".join(_safe_local(p["name"]) for p in params_decl)
        call = "r._revlSelect().%s(%s)" % (_camel(mname), args)
        out.append(("\treturn %s" if ret else "\t%s") % call)
        out.append("}")
        out.append("")


def _config_fields_flag(has_config):
    # placeholder: config field membership isn't needed for ref detection,
    # config refs are explicit ('config' kind). Return empty set.
    return set()


def _emit_method_body(body, env: _Env, out, indent, ret_surface=None):
    pad = "\t" * indent
    for step in body:
        s = step.get("step")
        if s == "return":
            _emit_return(step.get("expr"), ret_surface, env, out, pad)
        elif s in ("let", "var"):
            name = _safe_local(step["name"])
            value_node = step.get("value") or {}
            if value_node.get("kind") == "list" and not value_node.get("items"):
                # `_comp_infer` reads an itemless literal as `List[Int]`, which
                # is only a guess; the annotation the frontend threads onto
                # the node, else where the binding flows, decides (#2898)
                pin = value_node.get("expected")
                surface = (pin if isinstance(pin, str) and pin.startswith("List[")
                           else _empty_list_type(step["name"], env.flow_hints,
                                                 env.method_body,
                                                 _comp_infer(value_node, env),
                                                 False))
            else:
                surface = _comp_infer(value_node, env)
            if surface is not None:
                env.var_types[step["name"]] = surface
            value = _expr(step["value"], env, surface)
            # item 280, the method-body twin: a user-variant binding must hold
            # its INTERFACE type, not the concrete case struct `:=` infers
            # (`o := OutcomeFound{...}`). A later `match` type-switches on it,
            # and Go rejects a type switch on a concrete struct ("o is not an
            # interface"). `_go_v3_stmt` has pinned this on the pure tier since
            # item 280; the method body reached the same shape only once the
            # combined renderer started carrying documents that declare a type
            # beside a component (issue #1321), and it never got the fix.
            go_t = (_go_v3_type(surface, _V3_TYPES)
                    if surface and _V3_TYPED_COMPONENTS and _V3_TYPES else "")
            # issue #1356, the same omission one type down: a bare integer or
            # float literal binding defaults to Go `int`/`float64` through
            # `:=`, and commit 2da3a0431 converged the v3 component tier on
            # int64. `var i = 0` then declared an `int` that no helper taking
            # the tier's Int accepts (`revlStrCharAt(path, i)`). `_go_v3_stmt`
            # has pinned the declared type on the pure tier since item 434;
            # this renderer never did.
            pinned = (_go_type(surface)
                      if _V3_MODE and surface in ("Int", "Float") else "")
            if go_t and _go_v3_is_interface(surface, _V3_TYPES):
                out.append("%svar %s %s = %s" % (pad, name, go_t, value))
            elif pinned in ("int64", "float64"):
                out.append("%svar %s %s = %s" % (pad, name, pinned, value))
            else:
                out.append("%s%s := %s" % (pad, name, value))
            out.append("%s_ = %s" % (pad, name))
        elif s == "assign":
            name = _safe_local(step["name"])
            out.append("%s%s = %s" % (pad, name,
                                      _expr(step["value"], env,
                                            env.var_types.get(step["name"]))))
        elif s == "effect":
            wit = _witnessed_extern(step.get("acquire"))
            if wit is not None:
                # item 318: a witnessed crossing PER TOOL CALL — park its
                # inverse on the component's activation frame, not as a bracket.
                _emit_method_witnessed_step(out, pad, step, wit, env)
            else:
                _emit_effect_step(step, env, out, indent)
        elif s == "emit":
            # item-247 method-body remainder: a method-body `emit ... compensate
            # ...` is a first-class COMPENSATION on the component's activation
            # frame, NOT a plain call that drops the offset (the silent-wrong
            # placeholder this fixes) and NOT a `ctx.Effect` bracket (which stc-go
            # disposes at the wrong time — the disposal-ordering hazard the
            # method-witnessed seam avoids). Fire the emission inline, then park
            # the offset via `registerMethodCompensation`: discharged on a clean
            # commit (the emission was the deliverable), enqueued for Phase 2 on
            # abort (fired after every proof inverse, guarded, residue-collected).
            # The frame is reached the same way as the witnessed seam
            # (`receiver.revlFrame`, wired at provide construction).
            env.declared_skip = step.get("expr")
            emit_call = _expr(step["expr"], env)
            env.declared_skip = None
            if not _is_ui_crossing(step.get("expr"), env):
                emit_call = _journal_service_emit(step.get("expr"), emit_call)
            if _is_ui_crossing(step.get("expr"), env):
                # issue #1369: a computer-use crossing registers its own
                # compensation, the site-spelled one or else the declared one,
                # even when it panics (`revlUiCross`)
                _emit_ui_crossing_step(step, emit_call, env, out, pad)
                continue
            out.append("%s%s" % (pad, emit_call))
            # one compensation per crossing, registered after the fire: the
            # site-spelled clause, else the extern's own declared one (item
            # 254, issues #1592 and #1902).
            for comp_node in _emit_compensations(step):
                compensate_call = _journal_service_comp(comp_node, _expr(comp_node, env))
                key, method = _call_descriptor(comp_node)
                frame = env.ui_scope or "%s.revlFrame" % env.receiver
                # By-value capture for the offset, on the same footing as an
                # `undo` (see `_emit_pins`). The offset runs in Phase 2 of an
                # abort, so a `var` the body reassigns afterwards would move what
                # it offsets. A pin cannot shadow in the method scope itself
                # (that would rebind the name for the REST of the body), so the
                # registration goes inside a nothing-taking closure whose inner
                # scope the shadow belongs to. Emitted only where there is
                # something to pin.
                pins: list = []
                _emit_pins(step, "compensate", pins, pad + "\t")
                if pins:
                    out.append("%sfunc() {" % pad)
                    out.extend(pins)
                    inner_pad = pad + "\t"
                else:
                    inner_pad = pad
                out.append("%s%s.registerMethodCompensation(%s, %s, func() error { %s; return nil })" %
                           (inner_pad, frame, _go_string(key), _go_string(method), compensate_call))
                if pins:
                    out.append("%s}()" % pad)
                global _COMP_NEEDS_TEARDOWN, _COMP_NEEDS_METHOD_WITNESSED
                _COMP_NEEDS_TEARDOWN = True
                # the EXT frame (deferred slice, Abort, the registerMethod* seam)
                # is what a method-registered entry parks onto — the same
                # apparatus the method-witnessed path needs.
                _COMP_NEEDS_METHOD_WITNESSED = True
        elif s == "let-effect":
            # item 397: the ONLY let-effect admitted in a provide-method body is
            # a result-declared host CAS (`insert_if_absent`). The bind is a
            # local `bool`; the site-spelled undo is registered on the same
            # per-activation accumulator as the bare method-body effect
            # (`r.ctx.Effect`), guarded on the result so a `false` CAS's inverse
            # is the identity.
            if not _is_map_cas(step.get("acquire")):
                raise EmitError("let-effect not allowed inside a provide method")
            bind = _safe_local(step["bind"])
            acquire = _expr(step["acquire"], env)
            undo = step.get("undo")
            ctx = env.ctx_ref()
            out.append("%svar %s bool" % (pad, bind))
            jref = _journal_ref(env)
            jrn = undo is not None and _bracket_writes_host_map(step)
            out.append("%s%s.Effect(func() stc.Inverse {" % (pad, ctx))
            _emit_pins(step, "undo", out, pad + "\t")
            if jrn:
                # issue #2009: arm the journal before the forward write.
                out.append("%s\t%s.Begin()" % (pad, jref))
            out.append("%s\t%s = %s" % (pad, bind, acquire))
            if jrn:
                out.append("%s\treturn %s.Guard(func() error { if %s { %s }; return nil })"
                           % (pad, jref, bind, _expr(undo, env)))
            elif undo is not None:
                out.append("%s\treturn func() error { if %s { %s }; return nil }"
                           % (pad, bind, _expr(undo, env)))
            else:
                out.append("%s\treturn nil" % pad)
            out.append("%s})" % pad)
            out.append("%s_ = %s" % (pad, bind))
        elif s == "if":
            # issue #548: control flow over the method's value computation. The
            # arms are pure and their inner steps are ordinary method steps, so
            # they recurse through this same renderer — byte-for-byte the
            # fn-grammar `_go_v3_stmt` shape.
            out.append("%sif %s {" % (pad, _expr(step["cond"], env)))
            _emit_method_body(step.get("then") or [], env, out, indent + 1, ret_surface)
            if step.get("else"):
                out.append("%s} else {" % pad)
                _emit_method_body(step["else"], env, out, indent + 1, ret_surface)
            out.append("%s}" % pad)
        elif s == "while":
            out.append("%sfor %s {" % (pad, _expr(step["cond"], env)))
            _emit_method_body(step.get("body") or [], env, out, indent + 1, ret_surface)
            out.append("%s}" % pad)
        elif s == "for":
            bind = _safe_local(step["bind"])
            it_node = step.get("iterable")
            it_t = _comp_infer(it_node, env)
            if isinstance(it_t, str) and it_t.startswith("List[") and it_t.endswith("]"):
                env.var_types[step["bind"]] = it_t[5:-1]
            out.append("%sfor _, %s := range %s {" % (pad, bind, _expr(it_node, env)))
            out.append("%s\t_ = %s" % (pad, bind))
            _emit_method_body(step.get("body") or [], env, out, indent + 1, ret_surface)
            out.append("%s}" % pad)
        elif s == "break":
            out.append("%sbreak" % pad)
        elif s == "continue":
            out.append("%scontinue" % pad)
        else:
            raise EmitError("unsupported method step: %r" % (s,))


#: The one sentence every Opt value position this component world cannot hold
#: is refused with: a construction, a `None` argument, an Opt record field.
_OPT_VALUE_REFUSAL = (
    "Opt/Result construction is only supported in return position on "
    "the cordis-go tier (got a bare value) - the component world "
    "spells an Opt VALUE as `*T` and nothing in it consumes one; "
    "lift it into a helper fn instead")


def _construction_case(node):
    """(case, arg_nodes) when node builds Some/None/Ok/Err, else None."""
    if not isinstance(node, dict):
        return None
    k = node.get("kind")
    if k == "adt" and node.get("case") in ("Some", "None", "Ok", "Err"):
        return node["case"], node.get("args") or []
    if k == "call":
        callee = node.get("callee") or {}
        nm = callee.get("name") or callee.get("id")
        if nm in ("Some", "None", "Ok", "Err"):
            return nm, node.get("args") or []
    if k in ("var", "name"):
        nm = node.get("name") or node.get("id")
        if nm == "None":
            return "None", []
    return None


def _emit_return(expr, ret_surface, env: _Env, out, pad):
    """Emit a `return`, spreading an Opt/Result construction into the tuple
    convention (Opt[T] -> `v, ok`; Result[T,E] -> `v, e, ok`)."""
    if expr is None:
        out.append("%sreturn" % pad)
        return
    cc = _construction_case(expr)
    rs = ret_surface.strip() if isinstance(ret_surface, str) else ""
    if isinstance(expr, dict) and expr.get("kind") == "if" \
            and (rs.startswith("Opt[") or rs.startswith("Result[")):
        # A ternary in RETURN position over the tuple convention (issue #1376).
        # `Opt[T]` is `(T, bool)` here and `Result[T, E]` is `(T, E, bool)`, so
        # a branch that constructs one has no single-expression Go form and the
        # value IIFE the ordinary ternary arm builds cannot carry it — which is
        # why `(n > 0) ? Some(n) : None` refused while the same method written
        # as `if (n > 0) { return Some(n) }  return None` emitted. Spread the
        # ternary into that `if` statement instead and let each branch take the
        # ordinary return lowering. Recursive, so a nested ternary and a mixed
        # pair (one construction, one Opt-valued call) lower the same way.
        out.append("%sif %s {" % (pad, _expr(expr.get("cond"), env)))
        _emit_return(expr.get("then"), ret_surface, env, out, pad + "\t")
        out.append("%s}" % pad)
        _emit_return(expr.get("else"), ret_surface, env, out, pad)
        return
    if cc and rs.startswith("Opt[") and cc[0] in ("Some", "None"):
        inner = rs[4:-1]
        if cc[0] == "Some":
            out.append("%sreturn %s, true" % (pad, _expr(cc[1][0], env, inner)))
        else:
            out.append("%sreturn %s, false" % (pad, _go_zero(inner)))
        return
    if cc and rs.startswith("Result[") and cc[0] in ("Ok", "Err"):
        ok, err = _v3_split_generic(rs[7:-1])
        if cc[0] == "Ok":
            out.append("%sreturn %s, %s, true"
                       % (pad, _expr(cc[1][0], env, ok), _go_zero(err)))
        else:
            out.append("%sreturn %s, %s, false"
                       % (pad, _go_zero(ok), _expr(cc[1][0], env, err)))
        return
    if rs.startswith("Opt[") and isinstance(expr, dict) \
            and expr.get("kind") not in ("call", "host"):
        # Returning an Opt-valued expression (a `*T` pointer — e.g. an Opt
        # parameter) into the (T, bool) return convention: deref-or-default.
        # A call/host already yields the (T, bool) tuple, so it returns direct.
        inner = rs[4:-1]
        out.append("%sif _o := %s; _o != nil { return *_o, true }"
                   % (pad, _expr(expr, env, ret_surface)))
        out.append("%sreturn %s, false" % (pad, _go_zero(inner)))
        return
    if rs.startswith("Result[") and isinstance(expr, dict) \
            and expr.get("kind") == "builtin" \
            and expr.get("method") in _GO_CHECKED_FORMS:
        # The total forms answer a Result, carried on this tier as the
        # (T, E, bool) tuple: the multi-value IIFE returns straight into the
        # method's tuple signature.
        out.append("%sreturn %s" % (pad, _comp_checked_expr(expr, env)))
        return
    out.append("%sreturn %s" % (pad, _expr(expr, env, ret_surface)))


def _emit_pins(step, slot, out, pad):
    """Bind a derived inverse's mutable method-locals BY VALUE (docs/closures.md;
    `<slot>_captures`, computed by `src/revl/lower.py::_pin_inverse_captures`).

    A Go closure captures the enclosing VARIABLE, not its value, so an `undo`
    that reads a `var` the body reassigns after the effect registered would run
    at teardown against a value its forward step never used. `k := k` inside the
    effect closure is Go's own by-value snapshot: the inner scope shadows the
    method local for the whole closure, and the copy is taken when the closure
    runs, which is where the effect registers. `_ = k` follows because a pin the
    acquire happens not to mention would otherwise be an unused variable, which
    on this tier is a compile error rather than a warning.

    Emits nothing when the lowering found nothing to pin, so a body without one
    stays byte-identical."""
    for name in step.get(f"{slot}_captures") or []:
        local = _safe_local(name)
        out.append("%s%s := %s" % (pad, local, local))
        out.append("%s_ = %s" % (pad, local))


def _emit_effect_step(step, env: _Env, out, indent):
    """A bare `effect ... undo ...` step (inside Apply body or a method)."""
    pad = "\t" * indent
    acquire = _expr(step["acquire"], env)
    undo = step.get("undo")
    ctx = env.ctx_ref()
    jref = _journal_ref(env)
    jrn = undo is not None and _bracket_writes_host_map(step)
    out.append("%s%s.Effect(func() stc.Inverse {" % (pad, ctx))
    _emit_pins(step, "undo", out, pad + "\t")
    if jrn:
        # issue #2009: arm the host-map write journal BEFORE the forward write,
        # and close it where the inverse is REGISTERED (py's
        # `_revl_frame._journal_begin()` at backends/python/emit.py:2096, closed
        # by `Frame._guard`, backends/python/runtime.py:3690).
        out.append("%s\t%s.Begin()" % (pad, jref))
    out.append("%s\t%s" % (pad, acquire))
    if jrn:
        out.append("%s\treturn %s.Guard(func() error { %s; return nil })"
                   % (pad, jref, _expr(undo, env)))
    elif undo is not None:
        out.append("%s\treturn func() error { %s; return nil }"
                   % (pad, _expr(undo, env)))
    else:
        out.append("%s\treturn nil" % pad)
    out.append("%s})" % pad)


# --------------------------------------------------------------------------
# host binding types
# --------------------------------------------------------------------------

_BIND_HOST = {}  # bind name -> host type (populated per component)
_BIND_MAP_VALUE = {}  # Map bind name -> Go value type (item 113)
_BIND_IS_PTR = {}  # bind name -> whether the local/field is a pointer (item 320)
_FN_RET: dict = {}  # fn/extern name -> declared return type (item 320)


def _host_of_bind(bind):
    return _BIND_HOST.get(bind, "any")


def _bind_is_ptr(bind) -> bool:
    # item 320: host objects and spawn handles are live pointer resources
    # (`*T`); a value-typed acquisition (plain fn / service-method call) is a
    # plain value. Default True keeps host/spawn binds — the only kinds emitted
    # before item 320 — byte-identical.
    return _BIND_IS_PTR.get(bind, True)


def _bind_star(bind) -> str:
    return "*" if _bind_is_ptr(bind) else ""


def _acquire_value_go_type(acquire, services, requires) -> str:
    """Go VALUE type of a non-host/non-spawn `let-effect` acquisition (item
    320). Resolves a service-method call's declared return; falls back to
    `any`, which still holds any value result (so it compiles) when the
    return type cannot be resolved statically."""
    if not isinstance(acquire, dict):
        return "any"
    if acquire.get("kind") == "call" and "method" in acquire:
        target = acquire.get("target") or {}
        if target.get("kind") == "req":
            svc_name = (requires or {}).get(target.get("name"))
            svc = (services or {}).get(svc_name or "", {}) or {}
            method = (svc.get("methods") or {}).get(acquire.get("method"), {}) or {}
            rt = method.get("returns")
            if rt:
                return _go_type(rt) or "any"
    # A plain fn / extern acquisition (`kind == "fn"`, or a `call` with a
    # callee name): resolve the declared return type from the document's
    # fn/extern registry (item 320).
    name = acquire.get("name") or ((acquire.get("callee") or {}).get("name"))
    if name and name in _FN_RET:
        rt = _FN_RET.get(name)
        if rt:
            return _go_type(rt) or "any"
    return "any"


# --------------------------------------------------------------------------
# host Map value type (item 113, FR-4)
#
# The host `Map.new()` object is generic over its value type (`type Map[V any]`
# in the runtime), so a `Map[Str, Int]` counter or `Map[Str, List[Msg]]` ledger
# lowers Insert/Get against the *declared* value type instead of a hardcoded
# String. Go cannot infer `V` from the argument-less `MapNew()`, so emit must
# pin it at the acquisition. The value type is learned from `insert` call sites
# across the whole component (like backends/rust/emit.py's _map_value_rust_type)
# — the surface type of the value argument, then mapped to a Go type. No site
# pinning a concrete type falls back to `string` (the historical surface, and
# what a write-free / read-only Map keeps).
#
# The value type is learned from ANY map value-writing verb, not the literal
# name "insert": a CAS-only writer (`insert_if_absent`, item 397) must pin `V`
# just as `insert` does, or the Map would emit with the string default and
# mistype (item 402). Every value-writer takes the value as arg[1].
# --------------------------------------------------------------------------

# Map verbs that write a value at arg[1]; each pins the host Map's value type V.
_MAP_VALUE_WRITERS = ("insert", "insert_if_absent")

# item 397: the compare-and-set host verb whose bound result is a `bool` and
# whose site-spelled `undo` must be RESULT-GUARDED (registered only when the CAS
# actually inserted — a `false` CAS's inverse is the identity, so teardown never
# removes the winning claimant's entry).
_MAP_CAS_VERBS = ("insert_if_absent",)


def _is_map_cas(acquire) -> bool:
    """Whether a lowered acquisition node is a result-guarded map CAS."""
    return (isinstance(acquire, dict) and acquire.get("kind") == "call"
            and acquire.get("method") in _MAP_CAS_VERBS)


def _map_insert_value_types(node, bind, env, out):
    """Collect the surface types of the value argument at every map
    value-writing call (`insert`, `insert_if_absent`, ...) on `bind` inside an
    expression node (recurses). The value type `V` is inferred structurally
    from the value argument of ANY writer, never by matching a single verb
    name, so a CAS-only writer still pins a concrete `V` (item 402)."""
    if isinstance(node, dict):
        if node.get("kind") == "call" and node.get("method") in _MAP_VALUE_WRITERS:
            target = node.get("target")
            if (isinstance(target, dict)
                    and (target.get("id") or target.get("name")) == bind):
                args = node.get("args") or []
                if len(args) >= 2:
                    t = _comp_infer(args[1], env)
                    if t is not None and "Never" not in str(t):
                        out.append(t)
        for v in node.values():
            _map_insert_value_types(v, bind, env, out)
    elif isinstance(node, list):
        for x in node:
            _map_insert_value_types(x, bind, env, out)


def _infer_map_value_go_type(comp, services, bind):
    """The Go value type of the host Map bound to `bind`, learned from its
    `insert` sites across the activation body and every provide method. Falls
    back to `string` when nothing pins a concrete value type."""
    candidates: list[str] = []
    body = comp.get("body") or []
    for step in body:
        if step.get("step") == "provide":
            service = services.get(step.get("service") or "") or {}
            svc_methods = service.get("methods") or {}
            for method in step.get("methods") or []:
                decl = svc_methods.get(method.get("name") or "", {})
                ptypes = {p["name"]: p["type"] for p in decl.get("params", [])}
                env = _Env([], [], set(), params=list(ptypes),
                           receiver=_METHOD_RECEIVER)
                env.var_types.update(ptypes)
                for body_step in method.get("body") or []:
                    _scan_step_for_inserts(body_step, bind, env, candidates)
        else:
            env = _Env([], [], set())
            _scan_step_for_inserts(step, bind, env, candidates)
    for t in candidates:
        gt = _go_type(t)
        if gt and gt != "any":
            return gt
    return "string"


def _scan_step_for_inserts(step, bind, env, candidates):
    """Walk one component/method body step for `insert` value types, tracking
    `let`/`var` bindings so a value referenced through a local still types."""
    if not isinstance(step, dict):
        return
    kind = step.get("step")
    if kind in ("let", "var"):
        surface = _comp_infer(step.get("value"), env)
        if surface is not None:
            env.var_types[step.get("name")] = surface
        _map_insert_value_types(step.get("value"), bind, env, candidates)
        return
    for key in ("acquire", "undo", "value", "expr", "setup", "body",
                "then", "else"):
        v = step.get(key)
        if isinstance(v, list):
            for item in v:
                if item is not None and item.get("step"):
                    _scan_step_for_inserts(item, bind, env, candidates)
                else:
                    _map_insert_value_types(item, bind, env, candidates)
        elif isinstance(v, dict):
            if v.get("step"):
                _scan_step_for_inserts(v, bind, env, candidates)
            else:
                _map_insert_value_types(v, bind, env, candidates)


_REQ_SERVICE = {}  # req name -> service type
_CONFIG_TYPES: dict = {}  # config field name -> declared surface type
_SERVICES: dict = {}  # the document's service table, for method return types


def _service_of_req(name, services, reqs_map):
    return _REQ_SERVICE.get(name, "any")


# --------------------------------------------------------------------------
# components
# --------------------------------------------------------------------------

def _emit_config_struct(comp, out) -> bool:
    cfg = comp.get("config", [])
    if not cfg:
        return False
    name = _camel(comp["name"])
    out.append("type %sConfig struct {" % name)
    for f in cfg:
        out.append("\t%s %s" % (_camel(f["name"]), _go_type(f["type"])))
    out.append("}")
    out.append("")
    # Defaults constructor.
    out.append("func Default%sConfig() %sConfig {" % (name, name))
    out.append("\treturn %sConfig{" % name)
    for f in cfg:
        if f.get("default") is not None:
            out.append("\t\t%s: %s," % (_camel(f["name"]), _default_lit(f["default"], f["type"])))
    out.append("\t}")
    out.append("}")
    out.append("")
    return True


def _default_lit(value, t):
    gt = _go_type(t)
    if gt == "string":
        return _go_string(value)
    if gt == "bool":
        return "true" if value else "false"
    return str(value)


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


#: Component steps that run nothing in the activation: a `provide` block only
#: wires an impl value, and an `intercept` is load-site metadata.
_APPLY_WIRING_STEPS = ("provide", "intercept")


#: The error a recovered panic becomes in a lifecycle test (issue #2481): the
#: one line an activation failure carries (`panic: <v>`), then the go stack of
#: the panicking goroutine, so a fault in emitted glue (a nil dereference, an
#: index out of range) still names the frame it came from. Only the lifecycle
#: recover uses it: that report reaches the author's own `go test` run and
#: nothing else. The `Apply` recover keeps the one line, because its error
#: reaches the placement runner's log and FATAL lines, which carry one
#: redacted record per line (issue #814) and cannot redact a stack's host paths
#: or argument words. `revldebug` is aliased so no author name can shadow the
#: package; both renderers import it when the rendered body spells it.
_GO_RECOVERED_ERROR = 'fmt.Errorf("panic: %v\\n%s", r, revldebug.Stack())'
_GO_DEBUG_IMPORT = '\trevldebug "runtime/debug"'


def _emit_apply_header(body, out) -> None:
    """Open the component's `Apply` closure.

    stc-go runs `Apply` on a goroutine of its own with no `recover`, so a panic
    in an activation step, or in a provide method or extern the step calls,
    killed the process and the abort path never ran (issue #2464). An
    activation that runs a step recovers the panic into the error it returns,
    the same failed activation a `fail` step gives: stc-go marks the fiber
    failed and unwinds it, which replays the witnessed inverses and runs the
    compensations the body registered. A component whose body only wires its
    provide blocks runs no author code here and keeps the plain signature."""
    if all(step.get("step") in _APPLY_WIRING_STEPS for step in body or []):
        out.append("\t\tApply: func(ctx *stc.Context) (stc.Inverse, error) {")
        return
    out.append("\t\tApply: func(ctx *stc.Context) (_revlApplyInv stc.Inverse, _revlApplyErr error) {")
    out.append("\t\t\tdefer func() {")
    out.append("\t\t\t\tif r := recover(); r != nil {")
    out.append('\t\t\t\t\t_revlApplyInv, _revlApplyErr = nil, fmt.Errorf("panic: %v", r)')
    out.append("\t\t\t\t}")
    out.append("\t\t\t}()")


def _emit_component(comp, services, out):
    global _BIND_HOST, _REQ_SERVICE, _BIND_MAP_VALUE, _BIND_IS_PTR
    global _CONFIG_TYPES, _SERVICES
    name = comp["name"]
    _refuse_required_stream(comp, "cordis-go")
    cname = _camel(name)
    requires = comp.get("requires", {}) or {}
    provides = comp.get("provides", {}) or {}
    body = comp.get("body", []) or []

    # per-component maps
    # Keyed by the raw key AND by its binding: the tables are raw-keyed (the
    # compiler's wiring identity is the qualified string) while an IR `req`
    # node carries only the binding, and `_service_of_req` answers both.
    _REQ_SERVICE = dict(requires)
    _REQ_SERVICE.update({_key_binding(k): v for k, v in requires.items()})
    # the declared surface type of each config field, and the document's
    # service table. `_comp_infer` reads both to type a method-body receiver
    # (`config.label.length`, `svc.begin(x) + ":"`); without them the receiver
    # answered None and the builtin renderer guessed the List form.
    _CONFIG_TYPES = {f.get("name"): f.get("type")
                     for f in (comp.get("config") or []) if f.get("name")}
    _SERVICES = services or {}
    _BIND_HOST = {}
    _BIND_MAP_VALUE = {}
    _BIND_IS_PTR = {}
    for step in body:
        if step.get("step") == "let-effect":
            bind = step["bind"]
            acquire = step["acquire"]
            akind = acquire.get("kind")
            # item 320: only a `host` object or a `spawn` handle is a live
            # pointer resource. Any OTHER acquisition — a plain fn or a
            # service-method call — binds the call's VALUE result, so declare
            # it by the acquisition's actual return type, NOT as `*T`. Before
            # this every bound acquisition was emitted `var x *T`, which does
            # not compile when the acquisition returns a value type (e.g.
            # `let lock = effect db.query(..)` where `query` returns
            # `List[Row]`: `var lock *any` cannot hold `[]Row`).
            if _is_map_cas(acquire):
                # item 397: a CAS binds a checked `bool`, not a host pointer.
                host = "bool"
                _BIND_IS_PTR[bind] = False
            elif akind == "subscribe":
                # item 130: a `subscribe` bracket binds a live `*Subscription`
                # — a host resource whose inverse (`Close`) trips the cancel
                # channel, so it is a pointer resource exactly like a Pool.
                host = "Subscription"
                _BIND_IS_PTR[bind] = True
            elif akind in ("host", "spawn"):
                host = _host_type_of_acquire(acquire)
                # item 113 (FR-4): the host Map is generic over its value type.
                # Pin `V` from the component's `insert` sites so every reference
                # type (field, local, acquisition) instantiates `Map[V]`.
                if acquire.get("kind") == "host" and acquire.get("fn") == "Map.new":
                    gv = _infer_map_value_go_type(comp, services, bind)
                    _BIND_MAP_VALUE[bind] = gv
                    host = "%s[%s]" % (host, gv)
                _BIND_IS_PTR[bind] = True
            else:
                # `_REQ_SERVICE` is this component's `requires` keyed by raw
                # key AND by binding -- the same table `_by_binding` rebuilt.
                host = _acquire_value_go_type(acquire, services, _REQ_SERVICE)
                _BIND_IS_PTR[bind] = False
            _BIND_HOST[bind] = host

    binds = [s["bind"] for s in body if s.get("step") == "let-effect"]
    reqs = list(requires.keys())
    # item 173: a routed require (item 162 `routes` IR) has no single-realm
    # provider — it resolves per named realm through the emitted router struct,
    # never a `stc.Service`/`Inject` single handle. Empty for every routes-less
    # component, so such a component emits byte-identically to before.
    routes = comp.get("routes") or {}
    reqs_gated = [r for r in reqs if r not in routes]
    has_config = bool(comp.get("config"))

    # config struct
    _emit_config_struct(comp, out)

    # component constructor
    if has_config:
        out.append("func %s(cfg %sConfig) stc.Component {" % (cname, cname))
    else:
        out.append("func %s() stc.Component {" % cname)
    out.append("\treturn stc.Component{")
    out.append("\t\tName: %s," % _go_string(name))
    if reqs_gated:
        out.append("\t\tInject: []stc.Key{%s}," % ", ".join(_key_var(r) for r in reqs_gated))
    if provides:
        out.append("\t\tProvide: []stc.Key{%s}," % ", ".join(_key_var(p) for p in provides))
    _emit_apply_header(body, out)

    # item 243/247: a component using a witnessed effect or a compensation
    # needs the per-activation teardown accumulator. `_revlFrame` is created
    # FIRST, and its Phase-2 drain is registered as the FIRST `ctx.Effect`
    # call — stc-go's `unwind()` runs registered inverses LIFO (last
    # registered runs first), so being first-registered makes this the LAST
    # inverse to run in the unwind, i.e. after every bracket/transactional
    # inverse and every compensation-enqueue has already run (Phase 1 is
    # complete by construction before this fires). On a clean commit
    # `runCompensationPhase` is a no-op (a5a — compensations never ran, so
    # there is nothing to drain).
    needs_frame = _body_needs_frame(body)
    # issue #2009: the host-map write journal. `_revlJournal` is the activation's
    # arming frame — created only where a bracket is emitted, so a component with
    # none emits byte-identically to before.
    needs_journal = _body_needs_journal(body)
    if needs_journal:
        global _COMP_NEEDS_JOURNAL
        _COMP_NEEDS_JOURNAL = True
        out.append("\t\t\t_revlJournal := revlJournalNew()")
    if needs_frame or needs_journal:
        # issue #2009: the journal is judged on the BOTTOM of the unwind stack
        # -- py calls `_judge_frame` from `Frame.begin` (yielded FIRST, so
        # disposed LAST, backends/python/runtime.py:4327), never from `drain`.
        # That ordering is load-bearing: by the time this runs every bracket's
        # own inverse has already replayed, so a map that was released has set
        # its `closed` flag and the MAP's own check (`journalJudge` in `Drop`)
        # owns the report; this arm only covers a map still open at unload.
        if needs_frame:
            global _COMP_NEEDS_TEARDOWN
            _COMP_NEEDS_TEARDOWN = True
            out.append("\t\t\t_revlFrame := newRevlFrame()")
        tail = []
        if needs_frame:
            tail.append("_revlFrame.runCompensationPhase()")
        if needs_journal:
            tail.append("_revlJournal.Judge()")
        out.append("\t\t\tif err := ctx.Effect(func() stc.Inverse {")
        out.append("\t\t\t\treturn func() error { %s; return nil }" % "; ".join(tail))
        out.append("\t\t\t}); err != nil {")
        out.append("\t\t\t\treturn nil, err")
        out.append("\t\t\t}")

    env = _Env(binds, reqs, set(), receiver="")

    # requires -> Service resolution. A routed key gets a router value (its
    # emitted body re-resolves live per-realm handles per call) instead of a
    # single `stc.Service` handle.
    for rname, svc in requires.items():
        if rname in routes:
            out.append("\t\t\t%s := newRevlRouter%s%s(ctx)" %
                        (_req_field(rname), cname, _key_ident(rname)))
            continue
        out.append("\t\t\t%s, err := stc.Service[%s](ctx, %s)" %
                    (_req_field(rname), _camel(svc), _key_var(rname)))
        out.append("\t\t\tif err != nil {")
        out.append("\t\t\t\treturn nil, err")
        out.append("\t\t\t}")

    # component body steps (let-effect, effect, provide)
    for step in body:
        _emit_component_step(comp, step, services, env, out)

    # underscore-guard binds and reqs so unused locals never break the build.
    for b in binds:
        out.append("\t\t\t_ = %s" % _bind_field(b))
    for r in reqs:
        out.append("\t\t\t_ = %s" % _req_field(r))
    if has_config:
        out.append("\t\t\t_ = cfg")

    if needs_frame:
        # The activation's OWN returned Inverse is appended to stc-go's
        # inverses slice AFTER every `ctx.Effect` call the body made (stc-go
        # appends it once `Apply` returns, from the orchestrator's
        # `cmdApplied` handling), so it becomes the LAST-registered — hence
        # the FIRST to run on any later unwind. That is the commit marker:
        # flipping `committed` here, before any step's own inverse runs,
        # mirrors the py reference tier's `Frame.drain` (yielded last, so
        # cordis disposes it first). Reached only if `Apply` runs to
        # completion — a mid-body failure returns `nil, err` earlier and
        # this line never executes, so `committed` correctly stays false
        # (the Go zero value) on an abort.
        out.append("\t\t\treturn func() error { _revlFrame.commit(); return nil }, nil")
    else:
        out.append("\t\t\treturn nil, nil")
    out.append("\t\t},")
    out.append("\t}")
    out.append("}")
    out.append("")

    # provide-impl structs/methods
    for step in body:
        if step.get("step") == "provide":
            svc = step["service"]
            _emit_provide_impl(cname, step["name"], svc, step.get("methods", []),
                               services, binds, reqs, has_config, out)

    # item 173: one router struct per routed require, implementing the required
    # service interface by strict per-realm resolution + strategy + failover.
    for rkey, route in routes.items():
        _emit_go_router_struct(cname, rkey, requires[rkey], route, services, out)


def _collect_host_calls(node, acc):
    """Record (receiver, method) of every `host` expr not covered by the fixed
    host runtime (Pool / Map / Stream)."""
    if isinstance(node, dict):
        if node.get("kind") == "host":
            recv, _, meth = str(node.get("fn", "")).partition(".")
            # item 130: `Stream` has a REAL runtime on this tier (the cancel-
            # channel select, `_STREAM_PREAMBLE`), so it must not also get a
            # `func StreamSource(_args ...any) any` no-op stub — that would
            # redeclare the real constructor and drop the semantics.
            if recv and recv not in ("Pool", "Map", "Stream"):
                acc.add((recv, meth))
        for v in node.values():
            _collect_host_calls(v, acc)
    elif isinstance(node, list):
        for x in node:
            _collect_host_calls(x, acc)


def _stub_host_type(recv: str) -> str:
    """The Go type name a generated host stub declares for family `recv`.

    Agrees with `_host_type_of_acquire`, which is what types the `let`-bound
    receiver: placement mode renames the type when a declared record collides
    with it, and the bind's field type must be the same name the stub
    declares."""
    name = _camel(recv)
    if _V3_TYPED_COMPONENTS and name in _V3_TYPES:
        return "Revl" + name
    return name


def _collect_host_bind_methods(node, binds: dict, acc: set) -> None:
    """Record (family, verb) for every method called on a host-BOUND receiver.

    `let job = effect Job.run(..)` binds a host object, and `job.run("start")`
    inside a provide method lowers to `revlSelf.job.Run("start")`, a METHOD
    on the bind's type. The stub emitter only ever declared free functions, so
    the type had no such method and the package did not build (issue #1356).
    """
    if isinstance(node, dict):
        if node.get("kind") == "call" and "method" in node:
            target = node.get("target") or {}
            if target.get("kind") in ("name", "var"):
                family = binds.get(target.get("id") or target.get("name"))
                if family:
                    acc.add((family, str(node.get("method"))))
        for v in node.values():
            _collect_host_bind_methods(v, binds, acc)
    elif isinstance(node, list):
        for x in node:
            _collect_host_bind_methods(x, binds, acc)


def _collect_host_binds(node, binds: dict) -> None:
    """bind name -> host family, for every `let-effect` acquiring a host object
    beyond the fixed Pool/Map/Stream runtime."""
    if isinstance(node, dict):
        if node.get("step") == "let-effect":
            acquire = node.get("acquire") or {}
            if isinstance(acquire, dict) and acquire.get("kind") == "host":
                recv, _, _meth = str(acquire.get("fn", "")).partition(".")
                if recv and recv not in ("Pool", "Map", "Stream"):
                    binds[str(node.get("bind"))] = recv
        for v in node.values():
            _collect_host_binds(v, binds)
    elif isinstance(node, list):
        for x in node:
            _collect_host_binds(x, binds)


def _emit_host_stubs(ir) -> list[str]:
    """Deterministic stubs for host receivers this document references beyond
    Pool/Map (e.g. an awaited `Job.run`). Emitted only when referenced, so the
    Pool/Map-only scenarios stay byte-identical.

    Each referenced family gets a TYPE as well as its constructors, because
    `_host_type_of_acquire` types a `let`-bound receiver as `*Job`. Before
    issue #1356 only the free functions were emitted, so the bind's declared
    type was undefined and every verb called on the receiver was missing."""
    acc: set = set()
    _collect_host_calls(ir, acc)
    binds: dict = {}
    _collect_host_binds(ir, binds)
    methods: set = set()
    _collect_host_bind_methods(ir, binds, methods)
    if not acc and not methods:
        return []
    out = ["// ---- generated host stubs (hosts beyond the fixed runtime) ----------"]
    families = sorted({recv for recv, _ in acc} | {recv for recv, _ in methods})
    bound = {recv for recv in binds.values()}
    for recv in families:
        out.append("// %s is a deterministic stub for a host family with no"
                   " runtime on this tier." % _stub_host_type(recv))
        out.append("type %s struct{}" % _stub_host_type(recv))
        out.append("")
    for recv, meth in sorted(acc):
        # A constructor whose result a `let-effect` binds answers the family
        # pointer the bind is declared as; one nothing binds keeps `any`, so
        # the Pool/Map-free scenarios that only `await` a host verb move no
        # bytes beyond the type declaration above.
        ret = "*%s" % _stub_host_type(recv) if recv in bound else "any"
        body = ("&%s{}" % _stub_host_type(recv)) if recv in bound else "nil"
        out.append("func %s(_args ...any) %s {" % (_camel(recv) + _camel(meth), ret))
        out.append("\thostRecord(%s)" % _go_string("%s.%s" % (recv, meth)))
        out.append("\treturn %s" % body)
        out.append("}")
        out.append("")
    for recv, meth in sorted(methods):
        out.append("func (_h *%s) %s(_args ...any) any {"
                   % (_stub_host_type(recv), _camel(meth)))
        out.append("\thostRecord(%s)" % _go_string("%s.%s" % (recv, meth)))
        out.append("\treturn nil")
        out.append("}")
        out.append("")
    return out


# --------------------------------------------------------------------------
# witnessed effects + compensation: the three-entry-kind teardown loop
# (items 243/247, docs/design/teardown-contract.md)
# --------------------------------------------------------------------------


def _witnessed_extern(acquire):
    """The witnessed extern descriptor a step's acquisition calls, or None.

    A witnessed effect (item 243) is spelled as a component-step call to a
    `witnessed` extern; the step's acquisition renders as an IR `fn` node
    (`{"kind": "fn", "name": ..., "args": [...]}`), so matching its name
    against `_WITNESSED_EXTERNS` is how the emitter tells a transaction from
    an ordinary bracket. Returns None for every other acquisition, so a
    non-witnessed effect emits exactly as before (mirrors backends/python/
    emit.py `_ComponentEmitter._witnessed_extern`)."""
    if not _WITNESSED_EXTERNS or not isinstance(acquire, dict):
        return None
    if acquire.get("kind") != "fn":
        return None
    return _WITNESSED_EXTERNS.get(acquire.get("name"))


def _method_body_has_witnessed(body) -> bool:
    """True iff a provide-METHOD body (a flat step list) carries a witnessed
    `effect` step (item 318). `let-effect` is not allowed inside a method, so a
    witnessed crossing there is always a bare `effect` step calling a witnessed
    extern."""
    for step in body or []:
        if step.get("step") == "effect" and _witnessed_extern(step.get("acquire")) is not None:
            return True
    return False


_REVL_DECLARED = '''// revlDeclared registers the compensation an extern DECLARES (item 254) for a
// call in a value position of a provide method (a let, a return, an argument,
// a nested operand; issue #1592). Go evaluates the argument v, the
// call itself, before revlDeclared runs, so the offset is parked only once the
// call has returned, exactly as a method-body emit statement parks it.
func revlDeclared[T any](f *RevlFrame, v T, key, method string, run func() error) T {
	f.registerMethodCompensation(key, method, run)
	return v
}
'''


_REVL_UI_TRANSACTION = '''// ---- the UI transaction unit (item 522 slice 3, issue #1369) ----
// The go mirror of backends/python/runtime.py's `Frame.ui_transaction` and
// `declared_crossing`. A provide method that crosses a computer-use verb is
// one unit. The method holds its scope explicitly (`_revlUi`), since go has
// no context-local storage: every registration and every computer-use
// crossing in the method body goes through it, so two concurrent calls on
// one activation never see each other's entries.
//
// The scope buffers what the call registers. A call that returns flushes the
// buffer onto the activation frame in registration order, where the entries
// wait for the activation's verdict as before. A unit whose call panics
// settles its own entries instead: Phase 1 replays its witnessed inverses
// newest first, Phase 2 runs its compensations newest first, each
// continue-and-record, the run is recorded, and the panic propagates
// unchanged. The entries never reach the frame, so neither the clean unload
// after the failed call (which would discharge them) nor a later Abort()
// (which would run them twice) sees them. A call scope (`settles` false)
// flushes on a panic too.

// RevlUiRan is one compensation a settled unit ran: the crossing it offsets
// ("" for an entry with no crossing), the compensation, and whether it failed.
type RevlUiRan struct {
	Step         string
	Compensation string
	Failed       bool
}

// RevlUiRun is the record a settled unit leaves, the go form of the py
// tier's `Frame.ui_transaction_runs` entry.
type RevlUiRun struct {
	Unit       string   // "<key>.<method>"
	FailedStep string   // the crossing the call failed at, "" for none
	Crossed    []string // the computer-use crossings started, in order
	Error      string   // the panic value, rendered
	Ran        []RevlUiRan
	Replayed   []string // the witnessed inverses replayed, newest first
	Residue    []RevlTeardownRecord
}

type revlUiEntry struct {
	step      string
	witnessed func() error // a Phase-1 entry; nil for a compensation
	comp      revlCompEntry
}

type revlUiScope struct {
	frame      *RevlFrame
	name       string
	settles    bool
	crossed    []string
	failedStep string
	entries    []revlUiEntry
}

var (
	_revlUiRunsMu sync.Mutex
	_revlUiRuns   = map[*RevlFrame][]RevlUiRun{}
)

// UiTransactionRuns is a snapshot of the runs this activation's settled
// units recorded, oldest first.
func (f *RevlFrame) UiTransactionRuns() []RevlUiRun {
	_revlUiRunsMu.Lock()
	defer _revlUiRunsMu.Unlock()
	return append([]RevlUiRun(nil), _revlUiRuns[f]...)
}

func (f *RevlFrame) uiScope(name string, settles bool) *revlUiScope {
	return &revlUiScope{frame: f, name: name, settles: settles}
}

// registerWitnessed buffers a witnessed inverse the call registered.
func (s *revlUiScope) registerWitnessed(method string, run func() error) {
	s.entries = append(s.entries, revlUiEntry{witnessed: run, comp: revlCompEntry{method: method}})
}

// registerMethodCompensation buffers a compensation that offsets no
// computer-use crossing (a site-spelled one, or another extern's declared one).
func (s *revlUiScope) registerMethodCompensation(key, method string, run func() error) {
	s.entries = append(s.entries, revlUiEntry{comp: revlCompEntry{key: key, method: method, run: run}})
}

func (s *revlUiScope) registerCrossing(step string, comp *revlCompEntry) {
	if comp != nil {
		s.entries = append(s.entries, revlUiEntry{step: step, comp: *comp})
	}
}

// revlUiDeclared is revlDeclared inside a scope.
func revlUiDeclared[T any](s *revlUiScope, v T, key, method string, run func() error) T {
	s.registerMethodCompensation(key, method, run)
	return v
}

// revlUiCross runs one computer-use crossing. It notes the crossing, and
// registers its compensation after the call returns. A crossing that panics
// is the step the call failed at, and still registers its own compensation:
// the panic says the substrate could not confirm the effect, which is not
// knowing it did not land.
func revlUiCross[T any](s *revlUiScope, step string, comp *revlCompEntry, call func() T) T {
	s.crossed = append(s.crossed, step)
	returned := false
	defer func() {
		if !returned {
			if s.failedStep == "" {
				s.failedStep = step
			}
			s.registerCrossing(step, comp)
		}
	}()
	v := call()
	returned = true
	s.registerCrossing(step, comp)
	return v
}

// revlUiCrossVoid is revlUiCross for a crossing that returns nothing.
func revlUiCrossVoid(s *revlUiScope, step string, comp *revlCompEntry, call func()) {
	revlUiCross(s, step, comp, func() struct{} { call(); return struct{}{} })
}

// exit is the scope's deferred close. It must be deferred directly, so its
// recover sees the method's panic.
func (s *revlUiScope) exit() {
	r := recover()
	if r == nil || !s.settles {
		s.flush()
		if r != nil {
			panic(r)
		}
		return
	}
	s.frame.uiSettle(s, r)
	panic(r)
}

// flush parks the buffered entries on the frame, in registration order.
func (s *revlUiScope) flush() {
	for _, e := range s.entries {
		if e.witnessed != nil {
			s.frame.registerMethodWitnessed(e.witnessed)
		} else {
			s.frame.registerMethodCompensation(e.comp.key, e.comp.method, e.comp.run)
		}
	}
	s.entries = nil
}

func (f *RevlFrame) residueCount() int {
	f.mu.Lock()
	defer f.mu.Unlock()
	return len(f.residue)
}

// uiSettle settles a failed unit's entries and records the run.
func (f *RevlFrame) uiSettle(s *revlUiScope, r any) {
	before := f.residueCount()
	run := RevlUiRun{
		Unit:       s.name,
		FailedStep: s.failedStep,
		Crossed:    append([]string{}, s.crossed...),
		Error:      fmt.Sprint(r),
	}
	run.Replayed = f.uiReplay(s.entries)
	run.Ran = f.uiCompensate(s.entries)
	run.Residue = f.Residue()[before:]
	_revlUiRunsMu.Lock()
	_revlUiRuns[f] = append(_revlUiRuns[f], run)
	_revlUiRunsMu.Unlock()
}

// uiReplay is the unit's Phase 1: its witnessed inverses, newest first. Each
// one records its own restore-residue on a panic.
func (f *RevlFrame) uiReplay(entries []revlUiEntry) []string {
	replayed := []string{}
	for i := len(entries) - 1; i >= 0; i-- {
		if entries[i].witnessed != nil {
			_ = entries[i].witnessed()
			replayed = append(replayed, entries[i].comp.method)
		}
	}
	return replayed
}

// uiCompensate is the unit's Phase 2: its compensations, newest first, under
// the same per-call bound and budget as an abort's Phase 2.
func (f *RevlFrame) uiCompensate(entries []revlUiEntry) []RevlUiRan {
	ran := []RevlUiRan{}
	budget := revlEnvDurationMS("REVL_COMPENSATION_BUDGET_MS", 5000)
	perCall := revlEnvDurationMS("REVL_COMPENSATION_PER_CALL_MS", 1000)
	deadline := time.Now().Add(budget)
	for i := len(entries) - 1; i >= 0; i-- {
		e := entries[i]
		if e.witnessed != nil {
			continue
		}
		bound := revlNoCompensationBound
		if perCall != 0 {
			bound = perCall
		}
		if budget != 0 {
			remaining := time.Until(deadline)
			if remaining <= 0 {
				f.uiNotAttempted(e.comp)
				continue
			}
			if remaining < bound {
				bound = remaining
			}
		}
		before := f.residueCount()
		f.runOneCompensation(e.comp, bound)
		ran = append(ran, RevlUiRan{Step: e.step, Compensation: e.comp.method,
			Failed: f.residueCount() > before})
	}
	return ran
}

func (f *RevlFrame) uiNotAttempted(entry revlCompEntry) {
	f.recordResidue(RevlTeardownRecord{
		Kind: "compensation-residue", CrossingKey: entry.key, CrossingMethod: entry.method,
		ErrorType: "deadline-expired",
		ErrorMessage: "the phase-2 compensation budget (REVL_COMPENSATION_BUDGET_MS) expired " +
			"before this compensation started",
		Outcome: "not-attempted", AttemptedPhase: 2, Referent: entry.key,
		Hint: "the phase-2 budget expired before " + entry.key + "." + entry.method +
			" ran; verify and finish by hand",
	})
}
'''


def _ui_transaction_facts(ir: dict) -> tuple[set, dict]:
    """Issue #1369 (item 522 slice 3): the computer-use externs of the
    document, by name, and the provide methods that run in a scope, as
    `{(component, key, method): "ui_transaction" | "call_scope"}`.

    The same derivation as the py and ts emitters, from `revl.ui_transaction`,
    the module `revl erase-report` prints the static run from, so the unit
    this tier settles is the unit the report describes. A method that crosses
    a computer-use verb is its UI transaction unit; one that only reaches such
    an extern gets a scope that never settles. FAIL-CLOSED: without the
    frontend, a document that declares a computer-use capability is refused
    rather than emitted with no unit. A document with none gets `(set(), {})`
    and is emitted byte-identically."""
    roots = {str(cap).split(".", 1)[0]
             for ext in ir.get("externs") or []
             for cap in ext.get("capabilities") or []}
    if not roots & {"ui", "screen"}:
        return set(), {}
    try:
        try:
            from revl import ui_family, ui_transaction  # noqa: PLC0415
        except ModuleNotFoundError:  # standalone `python3 emit.py`: src/ on the path
            import pathlib  # noqa: PLC0415
            src = pathlib.Path(__file__).resolve().parents[2] / "src"
            if src.is_dir() and str(src) not in sys.path:
                sys.path.insert(0, str(src))
            from revl import ui_family, ui_transaction  # noqa: PLC0415
    except Exception as error:  # noqa: BLE001 - frontend absent
        raise EmitError(
            "a computer-use extern needs the revl frontend to find its "
            "transaction unit (item 522), and it is not importable here: "
            f"{error}") from error
    index = ui_transaction._extern_index(ir)
    ui_externs = {name for name, entry in index.items()
                  if ui_family.reversibility(entry["token"]) is not None}
    if not ui_externs:
        return set(), {}
    units = {(plan["component"], plan["key"], plan["method"])
             for plan in ui_transaction.plans(ir)
             if plan["key"] != "<activation>"}
    scopes: dict = {}
    for comp in ir.get("components") or []:
        for entry in comp.get("body") or []:
            if not isinstance(entry, dict) or entry.get("step") != "provide":
                continue
            for method in entry.get("methods") or []:
                key = (comp.get("name"), entry.get("name"), method.get("name"))
                if key in units:
                    scopes[key] = "ui_transaction"
                elif _calls_any(method.get("body"), ui_externs):
                    scopes[key] = "call_scope"
    return ui_externs, scopes


def _calls_any(node, names: set) -> bool:
    """Whether *node* (any IR subtree) calls one of *names*."""
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in names:
            return True
        return any(_calls_any(value, names) for value in node.values())
    if isinstance(node, list):
        return any(_calls_any(item, names) for item in node)
    return False


def _set_ui_facts(ir: dict) -> None:
    """Issue #1369: compute this document's computer-use externs and scoped
    provide methods. The scopes are keyed by the identity of the method dict
    the renderer walks, so `_emit_provide_impl` needs no component name."""
    global _UI_EXTERNS, _UI_METHOD_SCOPES, _COMP_NEEDS_UI
    names, scopes = _ui_transaction_facts(ir)
    _UI_EXTERNS = {ext.get("name"): ext for ext in ir.get("externs") or []
                   if ext.get("name") in names}
    _UI_METHOD_SCOPES = {}
    _COMP_NEEDS_UI = False
    for comp in ir.get("components") or []:
        for entry in comp.get("body") or []:
            if not isinstance(entry, dict) or entry.get("step") != "provide":
                continue
            for method in entry.get("methods") or []:
                kind = scopes.get((comp.get("name"), entry.get("name"), method.get("name")))
                if kind is not None:
                    _UI_METHOD_SCOPES[id(method)] = (
                        "%s.%s" % (entry.get("name"), method.get("name")),
                        kind == "ui_transaction")


def _ui_method_scope(method):
    """`(unit name, settles)` for a provide method that runs in a scope, else None."""
    return _UI_METHOD_SCOPES.get(id(method))


def _ui_comp_literal(comp_node, env) -> str:
    """The `*revlCompEntry` a computer-use crossing registers, or `nil`. A
    compensation through a service `emission` method is journalled, as at
    every other compensation site (issue #2373)."""
    if comp_node is None:
        return "nil"
    key, method = _call_descriptor(comp_node)
    call = _journal_service_comp(comp_node, _expr(comp_node, env))
    return "&revlCompEntry{key: %s, method: %s, run: func() error { %s; return nil }}" % (
        _go_string(key), _go_string(method), call)


def _ui_cross_call(node, call: str, env, comp_node) -> str:
    """A call to a computer-use extern inside a scoped provide method (issue
    #1369): it renders through `revlUiCross`, which notes the crossing in the
    method's scope and registers `comp_node`, the crossing's compensation."""
    global _COMP_NEEDS_UI
    _COMP_NEEDS_UI = True
    ext = _UI_EXTERNS[node.get("name")]
    step = _go_string(node.get("name"))
    comp = _ui_comp_literal(comp_node, env)
    if ext.get("returns") is None:
        return "revlUiCrossVoid(%s, %s, %s, func() { %s })" % (env.ui_scope, step, comp, call)
    ret = _go_v3_type(ext.get("returns"), _V3_TYPES)
    return "revlUiCross(%s, %s, %s, func() %s { return %s })" % (
        env.ui_scope, step, comp, ret, call)


def _emit_ui_crossing_step(step, call: str, env, out, pad) -> None:
    """An `emit` statement whose call is a computer-use crossing inside a UI
    scope (issue #1369). One compensation per crossing (issue #1902): the
    site-spelled clause, else the extern's declared one. A site clause's
    by-value pins (see `_emit_pins`) go in a nothing-taking closure, as on the
    plain path."""
    comps = _emit_compensations(step)
    pins: list = []
    _emit_pins(step, "compensate", pins, pad + "\t")
    line = _ui_cross_call(step.get("expr"), call, env, comps[0] if comps else None)
    if not pins:
        out.append(pad + line)
        return
    out.append("%sfunc() {" % pad)
    out.extend(pins)
    out.append("%s\t%s" % (pad, line))
    out.append("%s}()" % pad)


def _is_ui_crossing(node, env) -> bool:
    return (bool(env.ui_scope) and isinstance(node, dict) and node.get("kind") == "fn"
            and node.get("name") in _UI_EXTERNS)


def _declared_call(node, call: str, env) -> str:
    """A call to an extern that declares its own `compensate`, in a value
    position of a provide method (issue #1592; the positions of #1511): it
    renders through `revlDeclared`, which registers the offset on the
    activation frame after the call returns. An `emit` statement's own call
    renders bare (`env.declared_skip`), because the statement registers it."""
    if not _COMPENSATED_EXTERNS or not env.declared_frame or node is env.declared_skip:
        return call
    ext = _COMPENSATED_EXTERNS.get(node.get("name"))
    if ext is None:
        return call
    global _COMP_NEEDS_DECLARED, _COMP_NEEDS_TEARDOWN, _COMP_NEEDS_METHOD_WITNESSED
    _COMP_NEEDS_DECLARED = True
    _COMP_NEEDS_TEARDOWN = True
    _COMP_NEEDS_METHOD_WITNESSED = True
    comp = _as_fn_call(ext["compensate"])
    key, method = _call_descriptor(comp)
    if env.ui_scope:
        # issue #1369: inside a UI scope the offset is the scope's until the
        # call returns
        return "revlUiDeclared(%s, %s, %s, %s, func() error { %s; return nil })" % (
            env.ui_scope, call, _go_string(key), _go_string(method), _expr(comp, env))
    return "revlDeclared(%s, %s, %s, %s, func() error { %s; return nil })" % (
        env.declared_frame, call, _go_string(key), _go_string(method), _expr(comp, env))


def _declared_comp(node):
    """The compensation the extern *node* calls declares, as a `fn` node, or None."""
    ext = _COMPENSATED_EXTERNS.get(node.get("name"))
    return _as_fn_call(ext["compensate"]) if ext is not None else None


def _reaches_declared(node) -> bool:
    """Whether any `fn` call in *node* (an IR subtree) names an extern that
    declares its own `compensate`."""
    if not _COMPENSATED_EXTERNS:
        return False
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in _COMPENSATED_EXTERNS:
            return True
        return any(_reaches_declared(v) for v in node.values())
    if isinstance(node, list):
        return any(_reaches_declared(v) for v in node)
    return False


def _compensated_table(externs) -> dict:
    """Emission externs that declare a `compensate` slot, by name (item 254)."""
    return {
        ext["name"]: ext for ext in externs
        if ext.get("class") == "emission" and ext.get("compensate") is not None
    }


def _as_fn_call(node):
    """An extern's declared slot is lowered in the pure-expression dialect
    (`{"kind": "call", "callee": {"kind": "var", ...}}`). Re-spell a bare named
    call as the component-site `fn` node the component renderer and
    `_call_descriptor` read. Anything else is returned as is."""
    if isinstance(node, dict) and node.get("kind") == "call" and "method" not in node:
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            return {"kind": "fn", "name": callee.get("name"),
                    "args": list(node.get("args") or [])}
    return node


def _emit_compensations(step) -> list:
    """The compensation an `emit` step registers: one per crossing (issue
    #1902). A site-spelled `compensate` clause REPLACES the emitted extern's
    own declared one (item 254, issue #1592); the declared one is the default
    only when the site spells none. The rule the py reference keeps. An extern
    is matched as a `fn`-kind call naming it (backends/python/emit.py
    `_compensated_extern`)."""
    if step.get("compensate") is not None:
        return [step["compensate"]]
    expr = step.get("expr")
    if _COMPENSATED_EXTERNS and isinstance(expr, dict) and expr.get("kind") == "fn":
        ext = _COMPENSATED_EXTERNS.get(expr.get("name"))
        if ext is not None:
            return [_as_fn_call(ext["compensate"])]
    return []


def _timer_has_compensate(step) -> bool:
    """True iff a `timer` step's firing emits an extern that declares its own
    `compensate`, so each firing registers onto the activation frame."""
    return any(_emit_compensations(em) for em in step.get("body") or [])


def _method_body_has_compensate(body) -> bool:
    """True iff a provide-METHOD body carries an `emit ... compensate ...` step
    (the item-247 method-body compensate remainder). Its compensation is parked
    on the component's activation frame (`registerMethodCompensation`), so the
    provide impl needs the `revlFrame` field exactly like a method-witnessed one.
    Unlike the activation-body site, a method-body compensation must NOT be a
    plain `ctx.Effect` disposer (it would fire on a clean unload — the item-247
    soundness bug this closes on go); the frame seam is what makes it abort-only,
    Phase-2, and discharged on commit."""
    for step in body or []:
        if step.get("step") == "emit" and _emit_compensations(step):
            return True
    # issue #1592: a call to an extern declaring a `compensate` in a value
    # position (a `let`, a `return`, an argument, a nested operand)
    return _reaches_declared(body)


def _provide_has_method_frame(provide_step) -> bool:
    """True iff any method of a `provide` step registers a per-tool-call entry
    onto the component activation frame — a witnessed effect (item 318) or an
    `emit ... compensate ...` (item-247 method-body remainder). Either makes the
    provide impl struct need a `revlFrame` field and the frame be handed to it."""
    return any(_method_body_has_witnessed(m.get("body"))
               or _method_body_has_compensate(m.get("body"))
               or _ui_method_scope(m) is not None
               for m in provide_step.get("methods", []) or [])


def _body_needs_frame(steps) -> bool:
    """True iff some step in `steps` (recursing into `if`/`then`/`else`) is a
    witnessed effect or an `emit ... compensate ...`, OR a `provide` block whose
    method registers a witnessed effect (item 318) — i.e. this component's Apply
    needs the `RevlFrame` teardown accumulator. A component using none of these
    gets no frame and emits byte-identically to before."""
    for step in steps or []:
        kind = step.get("step")
        if kind in ("let-effect", "effect") and _witnessed_extern(step.get("acquire")) is not None:
            return True
        if kind == "emit" and _emit_compensations(step):
            return True
        if kind == "timer" and _timer_has_compensate(step):
            return True
        if kind == "provide" and _provide_has_method_frame(step):
            return True
        if kind == "if":
            if _body_needs_frame(step.get("then")) or _body_needs_frame(step.get("else")):
                return True
    return False


def _journal_ref(env: _Env) -> str:
    """The `revlJournalFrame` expression in scope at the current emit site: the
    Apply's `_revlJournal` local, or the provide impl's `revlJournal` field
    inside a method body — the same seam `revlFrame` uses (issue #2009)."""
    if env.receiver:
        return "%s.revlJournal" % env.receiver
    return "_revlJournal"


_MAP_JOURNAL_VERBS = ("insert", "insert_if_absent", "remove")


def _node_writes_host_map(node) -> bool:
    """True iff `node` contains a call to a host-map WRITER (`insert`,
    `insert_if_absent`, `remove`) on a bind this component acquired as a
    `Map[V]` -- the only shape `Map.journalNote` records (issue #2009)."""
    if isinstance(node, dict):
        if node.get("kind") == "call":
            tgt = node.get("target") or {}
            if (isinstance(tgt, dict) and tgt.get("kind") == "name"
                    and node.get("method") in _MAP_JOURNAL_VERBS
                    and str(_BIND_HOST.get(tgt.get("id"), "")).startswith("Map[")):
                return True
        for v in node.values():
            if _node_writes_host_map(v):
                return True
    elif isinstance(node, (list, tuple)):
        for v in node:
            if _node_writes_host_map(v):
                return True
    return False


def _bracket_writes_host_map(step) -> bool:
    """True iff this `effect ... undo ...` bracket writes a host Map -- in its
    forward acquire, its block-`setup`, or its undo. Only such a bracket needs
    the #2009 write journal: `Map`'s own writers are the sole recorders, so a
    bracket that never touches a map (a `Pool.new()`/`Dispose()`, a
    `subscribe`/`Close`, a timer) emits byte-identically to before and its
    inverse text stays unwrapped.

    Also False whenever the document cannot READ the journal at all
    (`_JOURNAL_MODE`): the only reader on this tier is `assert no_residue` in a
    `lifecycle test`, so a document without one gets no journal runtime, no
    frame, and no per-bracket arming -- byte-identical to before the fold."""
    if not _JOURNAL_MODE:
        return False
    if _node_writes_host_map(step.get("acquire")):
        return True
    if _node_writes_host_map(step.get("undo")):
        return True
    for s in step.get("setup") or []:
        if _node_writes_host_map(s):
            return True
    return False


def _steps_have_bracket(steps) -> bool:
    """True iff some step in `steps` emits an `effect ... undo ...` bracket whose
    forward write must be journalled (issue #2009): a `let-effect`/`effect` step
    carrying an `undo`, recursing into `if`/`while`/`for` bodies and a
    block-effect's `setup`. A witnessed acquisition is NOT a bracket (it
    registers a transactional entry on the frame), so it arms no journal."""
    for step in steps or []:
        kind = step.get("step")
        if kind in ("let-effect", "effect") and step.get("undo") is not None:
            if (_witnessed_extern(step.get("acquire")) is None
                    and _bracket_writes_host_map(step)):
                return True
        if _steps_have_bracket(step.get("setup")):
            return True
        if kind == "if":
            if _steps_have_bracket(step.get("then")) or _steps_have_bracket(step.get("else")):
                return True
        elif kind in ("while", "for", "timer"):
            if _steps_have_bracket(step.get("body")):
                return True
    return False


def _provide_has_method_bracket(provide_step) -> bool:
    """True iff any method of a `provide` step carries an `effect ... undo ...`
    bracket, so the impl struct needs the `revlJournal` field and the activation
    journal is handed to it."""
    return any(_steps_have_bracket(m.get("body"))
               for m in provide_step.get("methods", []) or [])


def _body_needs_journal(steps) -> bool:
    """True iff some step in `steps` (recursing into `if`) emits a bracket, OR a
    `provide` block whose method brackets — i.e. this component's Apply needs the
    `revlJournalFrame` local (issue #2009). A component with no bracket gets none
    and emits byte-identically to before."""
    for step in steps or []:
        kind = step.get("step")
        if kind in ("let-effect", "effect") and step.get("undo") is not None:
            if (_witnessed_extern(step.get("acquire")) is None
                    and _bracket_writes_host_map(step)):
                return True
        if _steps_have_bracket(step.get("setup")):
            return True
        if kind == "provide" and _provide_has_method_bracket(step):
            return True
        if kind == "if":
            if _body_needs_journal(step.get("then")) or _body_needs_journal(step.get("else")):
                return True
    return False


def _call_descriptor(node) -> tuple[str, str]:
    """Best-effort static (key, method) naming for a residue record's
    `crossing`/`attempted` — the WAL discharge-descriptor's `receiver`/
    `method` (docs/design/teardown-contract.md, "WAL descriptor"), recovered
    directly from the AST at emit time (unlike the py reference tier's
    bytecode introspection, the Go emitter has the call site's own node in
    hand, so this is exact rather than best-effort-by-necessity)."""
    if not isinstance(node, dict):
        return ("call", "call")
    kind = node.get("kind")
    if kind == "call" and "method" in node:
        target = node.get("target") or {}
        key = target.get("name") or target.get("id") or "call"
        return (str(key), str(node.get("method")))
    if kind == "fn":
        name = str(node.get("name") or "call")
        return (name, name)
    if kind == "host":
        fn = str(node.get("fn", "call"))
        recv, _, meth = fn.partition(".")
        return (recv or fn, meth or fn)
    return ("call", "call")


def _witnessed_result_types(returns) -> tuple[str, str]:
    """`Result[W, E]` (a witnessed extern's declared return) -> the Go (W, E)
    type strings, resolved against the document's declared types — the
    typed-core mapper (`_go_v3_type`), not the host-world `_go_type`, because
    a witness is ordinarily a declared record (`Stash`), not a host scalar."""
    t = str(returns).strip()
    if not (t.startswith("Result[") and t.endswith("]")):
        raise EmitError(
            f"a witnessed extern must return Result[W, E], got {returns!r}")
    ok, err = _v3_split_generic(t[7:-1])
    return _go_v3_type(ok, _V3_TYPES), _go_v3_type(err, _V3_TYPES)


# The placeholder a confidential witness is written as in the durable WAL. Must
# equal `revl.taint.REDACTED_SECRET` / `confidential.REDACTED`: it is part of the
# log's on-disk contract, and `revl recover` reads it back to refuse a replay it
# cannot honestly perform (src/revl/recovery.py `_has_redacted_arg`) rather than
# addressing the wrong referent and reporting the miss as a clean rollback.
_REDACTED_SECRET = "<redacted:secret>"


def _wal_referent(ext: dict) -> str:
    """The Go expression for a witnessed inverse's referent argument in the WAL.

    Ordinarily the stringified witness. When the author declared the witness
    position confidential (`Result[Secret[W], E]`, the shape a fallible lease
    has to use) the descriptor gets the placeholder instead: `$REVL_WAL` is a
    plaintext file at rest, and a `Secret[T]` declaration authorises disclosure
    to the declared receiver, never a durable copy.

    Decided HERE, at the one point that writes the record, off a stamp the
    compiler put in the IR — not at each reader of the log. A tier with no
    value-registry of its own needs no registry for this: the confidentiality is
    positional and known before the program runs.

    The stamp covers only a witness the author declared `Secret[...]`. A witness
    that merely QUOTES a registered value (a lease id built from a key, a path
    built from a token) carries no stamp, so in secret mode the stringified
    witness also reads through the registry (`revlRedactText`) before it is
    stored, the way the java and rust WAL sinks scrub every descriptor argument
    and the py tier's `confidential.redact_args` does by value. A program that
    declares no `Secret[T]` has no registry and emits the call byte-identically."""
    if ext.get("secret_witness"):
        return _go_string(_REDACTED_SECRET)
    if _SECRET_MODE:
        return 'revlRedactText(fmt.Sprintf("%v", result))'
    return 'fmt.Sprintf("%v", result)'


def _emit_witnessed_step(out, pad, step, ext, env, bind: Optional[str]) -> None:
    """Emit a witnessed effect (item 243): run the mutation inside the SAME
    `ctx.Effect` the bracket path uses — `install` performs the forward
    action and returns the paired inverse, exactly stc-go's own contract —
    and on the `Ok` branch return a TRANSACTIONAL inverse: it DISCHARGES (a
    no-op; the mutation is the deliverable and persists) on a clean commit,
    and REPLAYS the declared inverse against the captured witness on an
    abort. On `Err` the install returns a nil inverse, so stc-go registers
    NOTHING (Ok-conditional — a failed mutation touched nothing, so it must
    schedule no rollback).

    A panicking inverse is caught and recorded as `restore-residue` (243 rule
    6 — the inverse is fallible by design) rather than propagating: Phase 1
    must run to completion no matter what one inverse does (docs/design/
    teardown-contract.md, "continue-and-record, uniform, two severities")."""
    global _WITNESSED_COUNTER
    _WITNESSED_COUNTER += 1
    n = _WITNESSED_COUNTER
    inner = pad + "\t"
    inner2 = inner + "\t"
    inner3 = inner2 + "\t"

    acquire = _expr(step["acquire"], env)
    ok_t, err_t = _witnessed_result_types(ext.get("returns"))
    result_t = "RevlResult[%s, %s]" % (ok_t, err_t)
    ok_t_full = "RevlOk[%s, %s]" % (ok_t, err_t)
    result_var = "_revlWit%d" % n
    ok_var = "_revlOk%d" % n
    isok_var = "_revlIsOk%d" % n

    ext_name = str(ext.get("name"))
    undo_node = ext.get("undo") or {}
    undo_callee = undo_node.get("callee") or {}
    undo_name = str(undo_callee.get("name") or undo_callee.get("id") or "undo")
    # `result` is the witnessed extern's own binder for the Ok payload passed
    # to its declared `undo` (docs/design/243-witnessed-externs.md, "Slice 1
    # as implemented" #1); naming the Go local literally `result` means the
    # generic name resolver's fallback (an unrecognised identifier renders
    # unchanged) already resolves the undo expression's `result` reference to
    # it — no env plumbing needed.
    undo_expr = _expr(undo_node, env)

    out.append("%svar %s %s" % (pad, result_var, result_t))
    out.append("%sif err := ctx.Effect(func() stc.Inverse {" % pad)
    out.append("%s%s = %s" % (inner, result_var, acquire))
    out.append("%sif %s, %s := %s.(%s); %s {" %
               (inner, ok_var, isok_var, result_var, ok_t_full, isok_var))
    out.append("%sresult := %s.Value" % (inner2, ok_var))
    out.append("%s_ = result" % inner2)
    if _RECORD_MODE:
        # item 322 Slice 1: the durable exit. At REGISTRATION (this closure runs
        # during Apply, when the mutation happens) write the discharge-descriptor
        # — the re-issuable named call recover replays LIFO to undo the mutation
        # — and fsync it, so a crash BEFORE commit is still recoverable from the
        # log alone. The witness is stringified as the referent argument.
        out.append('%srevlRecordTransactional(%s, %s, []string{%s})'
                   % (inner2, _go_string(ext_name), _go_string(undo_name),
                      _wal_referent(ext)))
    out.append("%sreturn func() (_revlErr error) {" % inner2)
    out.append("%sif _revlFrame.committed {" % inner3)
    out.append("%s\t// item 243 a5a: discharge — the mutation is the" % inner3)
    out.append("%s\t// deliverable and persists; witness GC'd (out of scope)." % inner3)
    out.append("%s\treturn nil" % inner3)
    out.append("%s}" % inner3)
    out.append("%sdefer func() {" % inner3)
    out.append("%s\tif r := recover(); r != nil {" % inner3)
    out.append("%s\t\t_revlFrame.recordResidue(RevlTeardownRecord{" % inner3)
    out.append("%s\t\t\tKind: %s, CrossingKey: %s, CrossingMethod: %s," %
               (inner3, _go_string("restore-residue"), _go_string(ext_name), _go_string(undo_name)))
    out.append("%s\t\t\tAttemptedCall: %s, AttemptedPhase: 1," % (inner3, _go_string(undo_name)))
    out.append("%s\t\t\tErrorType: %s, ErrorMessage: fmt.Sprint(r)," % (inner3, _go_string("panic")))
    out.append("%s\t\t\tOutcome: %s, Referent: %s," % (inner3, _go_string("failed"), _go_string(ext_name)))
    out.append("%s\t\t\tHint: %s + %s + %s," %
               (inner3, _go_string("the witnessed inverse "), _go_string(undo_name),
                _go_string(" panicked during abort replay; verify and finish by hand")))
    out.append("%s\t\t})" % inner3)
    out.append("%s\t}" % inner3)
    out.append("%s}()" % inner3)
    out.append("%s%s" % (inner3, undo_expr))
    out.append("%sreturn nil" % inner3)
    out.append("%s}" % inner2)
    out.append("%s}" % inner)
    out.append("%sreturn nil" % inner)
    out.append("%s}); err != nil {" % pad)
    out.append("%sreturn nil, err" % inner)
    out.append("%s}" % pad)
    if bind is not None:
        out.append("%s%s = %s" % (pad, bind, result_var))
    global _COMP_NEEDS_TEARDOWN
    _COMP_NEEDS_TEARDOWN = True


def _emit_method_witnessed_step(out, pad, step, ext, env) -> None:
    """Emit a witnessed effect inside a PROVIDE-METHOD body (item 318): the
    per-tool-call H1 seam, the go mirror of backends/python/emit.py's
    `_method_witnessed_step` + `Frame.transactional_method`.

    Run the forward mutation INLINE in the method (not inside a `ctx.Effect` —
    the activation-body path uses `ctx.Effect` because stc-go yields its inverse
    into the LIFO teardown stack, but a method body runs AFTER activation, so a
    `ctx.Effect` registered here would land LATER in that stack than the
    activation's commit marker and therefore run BEFORE it on a clean unload —
    reading `committed` still false and WRONGLY REVERTING THE DELIVERABLE, the
    exact disposal-ordering hazard item 318 found on py). Instead, on the `Ok`
    branch the extern's DECLARED inverse is PARKED on the component's activation
    frame via `registerMethodWitnessed`; the commit marker (`commit()`) disposes
    it once the commit-vs-abort bit is settled — discharge (no-op, the mutation
    persists) on a clean commit, replay against the captured witness on an abort.
    On `Err` nothing is parked (Ok-conditional): a failed mutation touched
    nothing, so it schedules no rollback.

    A panicking inverse is caught and recorded as `restore-residue` (243 rule 6),
    never propagated — the same continue-and-record discipline as the
    activation-body path."""
    global _WITNESSED_COUNTER, _COMP_NEEDS_TEARDOWN, _COMP_NEEDS_METHOD_WITNESSED
    _WITNESSED_COUNTER += 1
    n = _WITNESSED_COUNTER
    inner = pad + "\t"
    inner2 = inner + "\t"

    acquire = _expr(step["acquire"], env)
    ok_t, err_t = _witnessed_result_types(ext.get("returns"))
    result_t = "RevlResult[%s, %s]" % (ok_t, err_t)
    ok_t_full = "RevlOk[%s, %s]" % (ok_t, err_t)
    result_var = "_revlWit%d" % n
    ok_var = "_revlOk%d" % n
    isok_var = "_revlIsOk%d" % n

    ext_name = str(ext.get("name"))
    undo_node = ext.get("undo") or {}
    undo_callee = undo_node.get("callee") or {}
    undo_name = str(undo_callee.get("name") or undo_callee.get("id") or "undo")
    undo_expr = _expr(undo_node, env)
    # the enclosing component's activation frame, held as an impl-struct field
    # (`revlSelf.revlFrame`), wired at `provide` construction time.
    frame = "%s.revlFrame" % env.receiver

    out.append("%svar %s %s" % (pad, result_var, result_t))
    out.append("%s%s = %s" % (pad, result_var, acquire))
    out.append("%sif %s, %s := %s.(%s); %s {" %
               (pad, ok_var, isok_var, result_var, ok_t_full, isok_var))
    out.append("%sresult := %s.Value" % (inner, ok_var))
    out.append("%s_ = result" % inner)
    if env.ui_scope:
        # issue #1369: the inverse is the UI scope's until the call returns
        out.append("%s%s.registerWitnessed(%s, func() (_revlErr error) {"
                   % (inner, env.ui_scope, _go_string(undo_name)))
    else:
        out.append("%s%s.registerMethodWitnessed(func() (_revlErr error) {" % (inner, frame))
    out.append("%sif %s.committed {" % (inner2, frame))
    out.append("%s\t// item 318 a5a: discharge — the mutation is the deliverable" % inner2)
    out.append("%s\t// and persists; witness GC'd (out of scope)." % inner2)
    out.append("%s\treturn nil" % inner2)
    out.append("%s}" % inner2)
    out.append("%sdefer func() {" % inner2)
    out.append("%s\tif r := recover(); r != nil {" % inner2)
    out.append("%s\t\t%s.recordResidue(RevlTeardownRecord{" % (inner2, frame))
    out.append("%s\t\t\tKind: %s, CrossingKey: %s, CrossingMethod: %s," %
               (inner2, _go_string("restore-residue"), _go_string(ext_name), _go_string(undo_name)))
    out.append("%s\t\t\tAttemptedCall: %s, AttemptedPhase: 1," % (inner2, _go_string(undo_name)))
    out.append("%s\t\t\tErrorType: %s, ErrorMessage: fmt.Sprint(r)," % (inner2, _go_string("panic")))
    out.append("%s\t\t\tOutcome: %s, Referent: %s," % (inner2, _go_string("failed"), _go_string(ext_name)))
    out.append("%s\t\t\tHint: %s + %s + %s," %
               (inner2, _go_string("the witnessed inverse "), _go_string(undo_name),
                _go_string(" panicked during abort replay; verify and finish by hand")))
    out.append("%s\t\t})" % inner2)
    out.append("%s\t}" % inner2)
    out.append("%s}()" % inner2)
    out.append("%s%s" % (inner2, undo_expr))
    out.append("%sreturn nil" % inner2)
    out.append("%s})" % inner)
    out.append("%s}" % pad)
    _COMP_NEEDS_TEARDOWN = True
    _COMP_NEEDS_METHOD_WITNESSED = True


def _replay_count(node, tier: str):
    """The item-130 §4.5 last-n `replay(<n>)` a stream node carries, or None;
    refuse the durable cursor, the one stream surface this tier does not lower.

    Slice 2 arrived in three landings and nothing of it outlived them: the
    derived combinator chain (`map`/`filter`/`take`) is lowered as derived
    stream links inside the subscription's acquisition (see `_stream_chain`);
    all four §4.4 backpressure policies mirror the py reference's
    `Subscription._deliver` arm for arm; and the §8 `block` drain WINDOW arms
    against this tier's own clock coeffect (`revlScheduleAfter`/
    `RevlClockAdvance`, item 57), so its resume is the same deterministic
    timeline step it is on the reference rather than an early wall-clock guess.
    The other two blocking tiers still refuse the window, each for a reason of
    its own: rust has a clock but a `thread_local!` one, and java has no clock
    at all (it refuses an `advance` step by name).

    §4.5's last-n backlog is lowered too. The provider holds the newest n items
    in memory and a subscription that asks for k of them receives them through
    the provider's forward path before any live item (`StreamSubscribeReplay`).
    The py reference makes no recovery claim for that form either (its bracket
    is the ordinary closure-only one), so lowering it here agrees with the
    reference in full.

    The durable `replay(from: "<name>")` cursor is refused, for a reason of its
    own rather than for a clock. What makes it worth anything is §4.9: a durable
    cursor is what turns a crashed subscription from residue into a re-issuable
    descriptor, and that recovery surface is the WAL's, which lives on the py
    reference tier. A tier that resumed an in-memory position and called it
    durable would make a claim nothing backs. Refused at the provider's
    declaration as well as at the consumer's request, because a declared cursor
    nothing can resume is the same vacuous claim one end earlier."""
    replay = node.get("replay")
    if not replay:
        return None
    if "cursor" in replay:
        raise EmitError(
            "a durable stream `replay(from: …)` cursor is not lowered on the %s "
            "tier; a durable cursor is what makes a crashed subscription "
            "reconstructible rather than residue, and that recovery surface is "
            "the py reference tier's WAL (item 130 §4.5, §4.9). The last-n "
            "`replay(<n>)` form does lower here; try `--backend py` for the "
            "cursor" % tier)
    return int(replay["count"])


def _document_holds_stream(ir: dict) -> bool:
    """True when a component in this document holds a stream — a `subscribe`
    bracket, a `stream-iter` (`every … in` / `on … as`) body step, or a bare
    `Stream.*` provider acquisition (item 130).

    The pure typed-core path exists for documents whose component is incidental
    to a record/pure-fn/test case, and it DROPS those components. A stream
    component is never incidental: its subscription is a bracket with an inverse,
    and a program emitted without it would run, appear healthy, and never
    subscribe. So a document that holds a stream is diverted to the live stc-go
    path (which keeps the component AND materializes its record types) rather
    than routed to the pure path — the case a typed-event program always reaches,
    because the event's record declaration is what puts a `types` entry in the
    document in the first place.

    The ACQUISITION arm is the same rule applied to the same surface one step
    earlier. `let src = effect Stream.source() undo src.close()` with nothing
    reading it is the source-only program every lowered tier is required to emit
    (tests/test_stream_reactive.py::
    test_source_only_program_still_emits_on_the_lowered_tiers), and it opens a
    live host listener with a `Close` inverse on the teardown stack — exactly
    what makes a stream component non-incidental. It carries neither a
    `subscribe` flag nor a `stream-iter` step, though, so without this arm the
    document routed to the pure path and the provider and its inverse vanished
    with no diagnostic the moment anything top-level appeared beside it."""
    for comp in ir.get("components") or []:
        for step in comp.get("body") or []:
            if step.get("step") == "stream-iter" or step.get("subscribe"):
                return True
            acquire = step.get("acquire")
            if (isinstance(acquire, dict) and acquire.get("kind") == "host"
                    and str(acquire.get("fn") or "").startswith("Stream.")):
                return True
    return False


#: The top-level IR sections the live stc-go path does NOT render, and the
#: predicate that reads each off the document. It emits types, externs,
#: services, components and lifecycle tests; a top-level `fn` and a PLAIN
#: `test` block belong to the pure typed-core path, which is the path a stream
#: document is deliberately diverted AWAY from (`_document_holds_stream`). A
#: LIFECYCLE test is not in this table — `_emit_stc_lifecycle_tests` renders it
#: on the live path, and a windowed subscription driven by `advance` is exactly
#: the §8 program that needs both in one document. Held here so the diversion
#: states what it cannot carry instead of answering with a module quietly short
#: of a section.
_LIVE_PATH_DROPS = (
    ("functions", "a top-level `fn`",
     lambda ir: bool(ir.get("functions"))),
    ("tests", "a plain `test` block",
     lambda ir: any(not t.get("lifecycle") for t in (ir.get("tests") or []))),
)


def _refuse_stream_document_top_level(ir: dict) -> None:
    """Refuse a stream document carrying a top-level section the live stc-go
    path would drop (item 130).

    Item 130 routes a stream document to the live path because the pure typed-
    core path drops components and a dropped stream component is a program that
    silently never subscribes. The live path has a drop of its own in the other
    direction: it renders no top-level `fn` and no plain `test` block. So a
    document holding BOTH compiled either way to a module missing a section its
    author wrote, with no error on either side of the fork.

    There is no third path to send it down, so it is refused by name. A stream
    is the one thing in this document the tier cannot get wrong quietly: its
    contract is a live listener with an inverse, and the whole point of the
    diversion is that a tier says what it cannot lower rather than lowering
    something else."""
    for key, described, present in _LIVE_PATH_DROPS:
        if present(ir):
            raise EmitError(
                "this document holds a stream and declares %s; the stream is "
                "lowered on the live stc-go path, which renders types, externs, "
                "services, components and lifecycle tests but NOT `%s`, and the "
                "pure typed-core path that does render them drops the component "
                "the stream lives in. Emitting either way would answer with a "
                "module missing a section you wrote, so the tier refuses by name "
                "instead (item 130 §4.6) — split the %s into its own document, "
                "or try `--backend py`" % (described, key, key))


def _component_is_observable(comp: dict) -> bool:
    """Does dropping this component lose something the author wrote?

    The pure typed-core path routes PAST components (see `_emit`), which is
    right for a document whose component is scaffolding around the record or
    pure-fn shape the corpus case is actually about — an empty component, or a
    bare `provides` with no methods, renders to nothing anyone can call. A
    component with a method body or an activation step is a different matter:
    dropping it answers with a module whose routes are simply absent.

    So this is the routing predicate that decides between the two (issue
    #1321): False keeps the document on the pure path, byte-for-byte with the
    frozen fixtures, and True sends it to `_emit_v3_combined`, which renders
    the declarations AND the components in one package. The self-host port
    mirrors it in `selfhost/emit_go.rvl::component_is_observable`, because the
    documents it answers for are exactly the ones whose byte agreement with
    this tier the port's marker suppression may keep."""
    if comp.get("body"):
        return True
    for step in comp.get("provides") or []:
        if step.get("methods"):
            return True
    return False


def _stream_head(node, env) -> str:
    """The stream a `subscribe` acquires: a plain source, or a `merge(a, b)`
    fan-in (item 130 Slice 3). Recursive — a merged stream is itself a stream.
    Every link is a DERIVED stream OWNED by the subscription, so `Close` unwinds
    the whole chain off the ONE bracket the subscribe registers and each plain
    source is left to its own."""
    if isinstance(node, dict) and node.get("kind") == "stream-merge":
        args = ", ".join(_stream_head(src, env)
                         for src in node.get("sources") or [])
        return "StreamMerge(%s)" % args
    return _expr(node, env)


def _stream_stage_arrow(stage: dict, env, tier: str) -> str:
    """Render ONE combinator's pure transform as a Go closure over the tier's
    stream item (item 130 Slice 2, rule 3.5).

    The general `arrow` value has no lowering in the stc-go component world (see
    `_expr`), and that limit stands: an arrow in an arbitrary component position
    still has no type to render against. A combinator's transform is a different
    animal — ONE parameter, ONE pure expression, and a known item type (stream
    items are `string` on this tier, the same recovery `every … in` makes) — so
    it is rendered here against that type instead of through the general arrow
    arm. Nothing else in a component body gains an arrow lowering.

    The purity of the body is the FRONTEND's guarantee (lower.py refuses a stage
    whose transform reaches an effect or a suspension), so this renders a plain
    expression and never a bracket.
    """
    fn = stage.get("fn") or {}
    params = fn.get("params") or []
    if fn.get("kind") != "arrow" or len(params) != 1:
        raise EmitError(
            "a `%s` combinator needs a one-parameter pure arrow on the %s tier "
            "(item 130 rule 3.5)" % (stage.get("stage"), tier))
    name = params[0]
    ret = "bool" if stage.get("stage") == "filter" else "string"
    surface = "Bool" if stage.get("stage") == "filter" else "Str"
    saved_params = set(env.params)
    saved_types = dict(env.var_types)
    env.params = saved_params | {name}
    env.var_types[name] = "Str"
    try:
        body = _expr(fn.get("body"), env, surface)
    finally:
        env.params = saved_params
        env.var_types = saved_types
    return "func(%s string) %s { return %s }" % (_safe_local(name), ret, body)


def _stream_chain(head, stages, env, tier: str) -> str:
    """The `subscribe` head wrapped in its derived-stream combinator chain
    (item 130 Slice 2, §1).

    Left to right, so `src.filter(p).map(f)` filters first and the LAST link is
    the subscription's immediate upstream — the same nesting the py reference
    builds from its `stages=[…]` list, so the two tiers agree item for item.
    Every link is DERIVED and owned by the subscription, so the whole chain
    unwinds off the ONE bracket the `subscribe` registers."""
    out = _stream_head(head, env)
    for stage in stages:
        kind = stage.get("stage")
        if kind == "take":
            count = stage.get("count")
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise EmitError(
                    "`take` needs a positive whole count, got %r" % (count,))
            out = "StreamTake(%s, %d)" % (out, count)
        elif kind == "map":
            out = "StreamMap(%s, %s)" % (out, _stream_stage_arrow(stage, env, tier))
        elif kind == "filter":
            out = "StreamFilter(%s, %s)" % (out,
                                            _stream_stage_arrow(stage, env, tier))
        else:  # pragma: no cover — the parser admits exactly three combinators
            raise EmitError("unknown stream combinator %r" % (kind,))
    return out


def _is_stream_next(expr) -> bool:
    """True for `<sub>.next()` where `<sub>` is a `subscribe` bracket's bind
    (item 130). The bind table already records the acquisition's Go type, so
    this recognises a subscription's suspension verb without re-walking the IR."""
    if not isinstance(expr, dict) or expr.get("kind") != "call":
        return False
    if expr.get("method") != "next":
        return False
    target = expr.get("target") or {}
    name = target.get("id") if target.get("kind") == "name" else None
    return name is not None and _BIND_HOST.get(name) == "Subscription"


def _host_type_of_acquire(acquire):
    if acquire.get("kind") == "host":
        recv = acquire["fn"].split(".")[0]
        name = _camel(recv)
        # placement mode renames the host-runtime type when a declared record
        # collides (see _host_runtime); the impl struct field must agree.
        if _V3_TYPED_COMPONENTS and name in _V3_TYPES:
            return "Revl" + name
        return name
    if acquire.get("kind") == "spawn":
        # A `spawn` acquisition binds a live instance handle, not a host object.
        return "RevlSpawnHandle"
    return "any"


def _go_fail_error(message, env: _Env) -> str:
    """The error value a component `fail` returns (issue #2379).

    The message is data, never a format string: a `%` in it must reach the
    caller verbatim. A literal with no `%` keeps the bare `fmt.Errorf("...")`
    form (it has no verb to misread, and the committed output stays as it was);
    anything else goes through `"%s"`.
    """
    return ("fmt.Errorf(%s)" if (
        isinstance(message, dict) and message.get("kind") == "lit"
        and isinstance(message.get("value"), str) and "%" not in message["value"]
    ) else 'fmt.Errorf("%%s", %s)') % _expr(message, env)


def _emit_component_step(comp, step, services, env: _Env, out, indent=3):
    s = step.get("step")
    cname = _camel(comp["name"])
    pad = "\t" * indent
    inner = pad + "\t"
    if s == "let-effect":
        bind = step["bind"]
        wit = _witnessed_extern(step.get("acquire"))
        if wit is not None:
            # item 243: a witnessed acquisition registers a TRANSACTIONAL
            # entry (not a bracket) — a dedicated codegen path, since its
            # result type is the extern's own Result[W, E], not the generic
            # host/spawn type `_host_of_bind` assumes.
            _emit_witnessed_step(out, pad, step, wit, env, bind=_bind_field(bind))
        else:
            # item 113: use the generic host type learned in _emit_component
            # (`Map[int64]`, `RevlMap[Msg]`, …), not the bare base name.
            host = _host_of_bind(bind)
            env.map_new_value = _BIND_MAP_VALUE.get(bind)
            acquire = _expr(step["acquire"], env)
            env.map_new_value = None
            undo = step.get("undo")
            out.append("%svar %s %s%s" % (pad, _bind_field(bind), _bind_star(bind), host))
            out.append("%sif err := ctx.Effect(func() stc.Inverse {" % pad)
            # A block-effect setup (`effect { let k = 1  Map.new() } undo …`)
            # runs its statements before the acquire, inside the effect closure.
            for setup_step in step.get("setup") or []:
                _emit_method_body([setup_step], env, out, indent + 1)
            jref = _journal_ref(env)
            jrn = undo is not None and _bracket_writes_host_map(step)
            if jrn:
                # issue #2009: arm the host-map write journal BEFORE the
                # acquisition's forward write (py `_journal_begin` at
                # backends/python/emit.py:2066).
                out.append("%s%s.Begin()" % (inner, jref))
            out.append("%s%s = %s" % (inner, _bind_field(bind), acquire))
            if jrn and _is_map_cas(step["acquire"]):
                # item 397: result-guarded undo — identity inverse on a `false`
                # CAS, so teardown never removes the winner's entry.
                out.append("%sreturn %s.Guard(func() error { if %s { %s }; return nil })"
                           % (inner, jref, _bind_field(bind), _expr(undo, env)))
            elif jrn:
                out.append("%sreturn %s.Guard(func() error { %s; return nil })"
                           % (inner, jref, _expr(undo, env)))
            elif undo is not None:
                if _is_map_cas(step["acquire"]):
                    out.append("%sreturn func() error { if %s { %s }; return nil }"
                               % (inner, _bind_field(bind), _expr(undo, env)))
                else:
                    out.append("%sreturn func() error { %s; return nil }"
                               % (inner, _expr(undo, env)))
            else:
                out.append("%sreturn nil" % inner)
            out.append("%s}); err != nil {" % pad)
            out.append("%sreturn nil, err" % inner)
            out.append("%s}" % pad)
    elif s == "effect":
        wit = _witnessed_extern(step.get("acquire"))
        if wit is not None:
            _emit_witnessed_step(out, pad, step, wit, env, bind=None)
        else:
            # bare effect step at component top level
            acquire = _expr(step["acquire"], env)
            undo = step.get("undo")
            jref = _journal_ref(env)
            jrn = undo is not None and _bracket_writes_host_map(step)
            out.append("%sif err := ctx.Effect(func() stc.Inverse {" % pad)
            if jrn:
                # issue #2009: arm the journal before the forward write.
                out.append("%s%s.Begin()" % (inner, jref))
            out.append("%s%s" % (inner, acquire))
            if jrn:
                out.append("%sreturn %s.Guard(func() error { %s; return nil })"
                           % (inner, jref, _expr(undo, env)))
            elif undo is not None:
                out.append("%sreturn func() error { %s; return nil }"
                           % (inner, _expr(undo, env)))
            else:
                out.append("%sreturn nil" % inner)
            out.append("%s}); err != nil {" % pad)
            out.append("%sreturn nil, err" % inner)
            out.append("%s}" % pad)
    elif s == "await":
        # cordis-go's Apply runs synchronously; an awaited host call is just a
        # blocking call whose result is discarded (the A1 ordering boundary is
        # the statement position, preserved here).
        if _is_stream_next(step.get("expr")):
            # item 130: `await sub.next()` on this tier is the blocking
            # cancel-channel `select` (design §4.6, the go row). Two of its three
            # outcomes are terminals, and they are NOT the same: `Closed` (an
            # orderly provider close, or the owner's own `close` tripping the
            # cancel channel) is an ordinary value the activation carries on
            # from, while `Faulted` (a provider abort, or a bounded-buffer
            # overflow under the default `error` policy) FAILS the activation —
            # so the accumulated prefix, subscription bracket included, reverts
            # LIFO and the stream is closed. Never a silent drop of either.
            out.append("%sif _, err := %s; err != nil {"
                       % (pad, _expr(step["expr"], env)))
            out.append("%sreturn nil, err" % inner)
            out.append("%s}" % pad)
        else:
            out.append("%s%s" % (pad, _expr(step["expr"], env)))
    elif s == "emit":
        # `emit X compensate Y` (item 247, docs/design/teardown-contract.md):
        # perform the emission; the compensation is a `compensation` entry,
        # not a bracket. On a clean commit it is DISCHARGED — never run, the
        # forward emission was the deliverable (a5a). On an abort it does NOT
        # run inline: it is ENQUEUED onto the frame's Phase-2 queue and runs
        # only after every bracket/transactional inverse has replayed
        # (Phase 1 first, in full, no matter what Phase 2 later does) —
        # `runCompensationPhase` drains the queue, best-effort and bounded,
        # via the goroutine-abandon pattern (go's per-tier obligation).
        emit_call = _journal_service_emit(step.get("expr"),
                                          _expr(step["expr"], env))
        # one compensation per crossing: the site-spelled clause, else the
        # emitted extern's own declared one (item 254, issues #1592 and
        # #1902), as the py reference registers it. The emission fires inside
        # it.
        compensations = _emit_compensations(step)
        for index, comp_node in enumerate(compensations):
            compensate_call = _journal_service_comp(comp_node, _expr(comp_node, env))
            key, method = _call_descriptor(comp_node)
            out.append("%sif err := ctx.Effect(func() stc.Inverse {" % pad)
            if index == 0:
                out.append("%s%s" % (inner, emit_call))
            out.append("%sreturn func() error {" % inner)
            out.append("%s\tif _revlFrame.committed {" % inner)
            out.append("%s\t\treturn nil // item 247 a5a: discharge — never runs" % inner)
            out.append("%s\t}" % inner)
            out.append("%s\t_revlFrame.enqueue(%s, %s, func() error { %s; return nil })" %
                       (inner, _go_string(key), _go_string(method), compensate_call))
            out.append("%s\treturn nil" % inner)
            out.append("%s}" % inner)
            out.append("%s}); err != nil {" % pad)
            out.append("%sreturn nil, err" % inner)
            out.append("%s}" % pad)
            global _COMP_NEEDS_TEARDOWN
            _COMP_NEEDS_TEARDOWN = True
        if not compensations:
            out.append("%s%s" % (pad, emit_call))
    elif s == "timer":
        # A `timer` step (item 57): a revertible schedule. Arming the timer is
        # the acquire, cancellation its derived inverse — wired into the SAME
        # `ctx.Effect` ledger (LIFO) that reverts a Pool or a provision, so
        # unloading the component provably cancels the timer with no orphaned
        # interval (residue-free, the leak the residue probe hunts cannot
        # occur). The clock does not advance on its own: RevlClockAdvance drives
        # it, so a firing is a deterministic timeline step, not a wall-clock
        # race (docs/time-coeffect.md). The firing closure holds the timer
        # body's emissions and runs at activation-time stratum with the
        # component's declared capabilities (each `emit` lowers through the same
        # path a top-level emission does, so G4/G8 reach is audited).
        global _COMP_NEEDS_TIMER, _TIMER_COUNTER
        global _COMP_NEEDS_METHOD_WITNESSED
        _COMP_NEEDS_TIMER = True
        mode = step.get("mode")
        schedule = "revlScheduleEvery" if mode == "every" else "revlScheduleAfter"
        interval = int(step.get("interval_ms"))
        _TIMER_COUNTER += 1
        handle = "_revlTimer%d" % _TIMER_COUNTER
        emissions = step.get("body") or []
        out.append("%svar %s *RevlTimer" % (pad, handle))
        out.append("%sif err := ctx.Effect(func() stc.Inverse {" % pad)
        out.append("%s%s = %s(%d, func() {" % (inner, handle, schedule, interval))
        for em in emissions:
            if em.get("step") != "emit":  # lowerer invariant (scope: emissions)
                raise EmitError("timer body carries emissions only, found %r"
                                % (em.get("step"),))
            out.append("%s\t%s" % (inner, _journal_service_emit(
                em.get("expr"), _expr(em.get("expr"), env))))
            # an emitted extern that declares its own `compensate` registers it
            # on every firing, after the fire (item 254, issue #1592). A firing
            # runs after activation, so it parks on the frame exactly like a
            # provide-method call does.
            for comp_node in _emit_compensations(em):
                key, method = _call_descriptor(comp_node)
                out.append("%s\t_revlFrame.registerMethodCompensation(%s, %s, func() error { %s; return nil })"
                           % (inner, _go_string(key), _go_string(method),
                              _journal_service_comp(comp_node, _expr(comp_node, env))))
                _COMP_NEEDS_TEARDOWN = True
                _COMP_NEEDS_METHOD_WITNESSED = True
        out.append("%s})" % inner)
        # the derived inverse: cancellation, yielded into the disposer stack.
        out.append("%sreturn func() error { %s.Cancel(); return nil }" % (inner, handle))
        out.append("%s}); err != nil {" % pad)
        out.append("%sreturn nil, err" % inner)
        out.append("%s}" % pad)
    elif s == "if":
        out.append("%sif %s {" % (pad, _expr(step.get("cond"), env)))
        for sub in step.get("then") or []:
            _emit_component_step(comp, sub, services, env, out, indent + 1)
        if step.get("else"):
            out.append("%s} else {" % pad)
            for sub in step["else"]:
                _emit_component_step(comp, sub, services, env, out, indent + 1)
        out.append("%s}" % pad)
    elif s == "fail":
        out.append("%sreturn nil, %s" % (pad, _go_fail_error(step.get("message"), env)))
    elif s == "provide":
        pname = step["name"]
        svc = step["service"]
        struct = "%s_%s" % (cname, _host_key(pname))
        # resolve method return types from service decl for the impl emit
        for m in step.get("methods", []):
            decl = services.get(svc, {}).get("methods", {}).get(m["name"], {})
            m["_ret"] = decl.get("returns")
        # build the impl value, wiring ctx + config + binds + reqs
        fields = ["ctx: ctx"]
        # item 318: hand the frame to a provide block whose method registers a
        # witnessed effect (the `_revlFrame` local exists — a method-witnessed
        # component always needs the frame, see `_body_needs_frame`).
        if _provide_has_method_frame(step):
            fields.append("revlFrame: _revlFrame")
        if _provide_has_method_bracket(step):
            # issue #2009: hand the activation's journal frame to a provide
            # block whose method brackets.
            fields.append("revlJournal: _revlJournal")
        if comp.get("config"):
            fields.append("cfg: cfg")
        for b in [x["bind"] for x in comp.get("body", []) if x.get("step") == "let-effect"]:
            fields.append("%s: %s" % (_bind_field(b), _bind_field(b)))
        for r in (comp.get("requires", {}) or {}).keys():
            fields.append("%s: %s" % (_req_field(r), _req_field(r)))
        out.append("%s_impl%s := &%s{%s}" % (pad, _key_ident(pname), struct, ", ".join(fields)))
        out.append("%sif _, err := ctx.Provide(%s, %s(_impl%s)); err != nil {" %
                   (pad, _key_var(pname), _camel(svc), _key_ident(pname)))
        out.append("%sreturn nil, err" % inner)
        out.append("%s}" % pad)
    elif s == "stream-iter":
        # item 130 Slice 4: `every <x> in <sub> { … }` on this blocking tier is
        # a plain for-loop over the cancel-channel `next` (design §4.6, the go
        # row). It adds NO runtime primitive: `Next` and `IsStreamClosed` are
        # the Slice 1/3 protocol this tier already lowers. Each turn:
        #
        #   * `next` parks in the cancel-channel select. A `Closed` terminal —
        #     an orderly provider close, OR the owner's own teardown tripping
        #     the cancel channel — is an ordinary value that ENDS the loop. It
        #     is not an item and never enters the body (running the effectful
        #     callback on it would be the silent-data invention §1 forbids);
        #   * a `Faulted` terminal is the error return. It is NOT caught: it
        #     fails the activation, so the accumulated prefix reverts LIFO with
        #     the subscription bracket on it and the stream is closed. That is
        #     the "a failed handler does not leave a subscription active"
        #     obligation (A8, §4.7), delivered by not catching anything.
        #
        # The core guarantee (§0) rides the `subscribe` bracket ABOVE the loop
        # exactly as Slice 1 proved it: unloading the owner trips the cancel
        # token, the parked `next` resolves as `Closed`, the loop exits, and
        # `close` runs on the same LIFO disposer stack — teardown never waits on
        # the provider (§9 Part A). Nested acquisitions in the body are refused
        # by the frontend (§4.7), so the body is emissions only, each rendered
        # through the same path a top-level `emit` takes.
        #
        # Slice 5's typed-event handler (`on <Event> as <e> in <sub>`) is THIS
        # loop with one gate added between the terminal test and the body — the
        # specialization §6 calls for, not a second lowering (mirrors the py
        # reference `_ComponentEmitter._stream_iter` and the ts emitter). The
        # contract is built ONCE above the loop, so the dedup memory is constant
        # in the length of the stream; the gate sits AFTER the await and after
        # the terminal test, so the `Closed` still ends the loop unvalidated and
        # the iteration boundary the guarantee rests on does not move. The go
        # tier cannot RAISE the way py/ts do, so a schema violation is the
        # `error` return `admit` hands back — the SAME shape a `Faulted` from
        # `Next` takes (`return nil, err`), which fails the activation and
        # reverts the prefix LIFO with the subscription bracket on it (§6, A8);
        # a duplicate is the `false, nil` that `continue`s and pulls the next
        # item. The plain `every … in` carries no `event` contract and lowers
        # byte-identically to before.
        global _STREAM_ITER_COUNTER
        _flag_stream()
        _STREAM_ITER_COUNTER += 1
        n = _STREAM_ITER_COUNTER
        itemvar = "_revlStreamItem%d" % n
        errvar = "_revlStreamErr%d" % n
        subject = _expr(step.get("subject"), env)
        bind = _safe_local(step.get("bind"))
        body = step.get("body") or []
        if not body:  # pragma: no cover — the parser rejects an empty body
            raise EmitError("an `every … in` body is empty")
        contract = step.get("event")
        gate = None
        if contract is not None:
            _flag_stream_event()
            # name/key stay RAW (validated, never mangled): the key indexes the
            # delivered item's raw JSON field and the schema's properties are
            # keyed the same way, so a mangle would break the lookup. The event
            # NAME is the emitted record type on this tier, so it goes through
            # `_v3_ident` to name the struct the item decodes into.
            ename = _v3_ident(contract.get("name"), "event name")
            key = _raw_go_ident(contract.get("key"), "event key")
            window = contract.get("window")
            if not isinstance(window, int) or window < 1:
                raise EmitError(
                    "event %r has a non-positive dedup window %r — the window "
                    "is bounded by construction" % (contract.get("name"), window))
            schema = _go_string(json.dumps(contract.get("schema")))
            gate = "_revlEvent%d" % n
            out.append('%s%s := StreamContract(%s, %s, %s, %d)' % (
                pad, gate, _go_string(contract.get("name")), schema,
                _go_string(key), window))
        out.append("%sfor {" % pad)
        out.append("%s%s, %s := %s.Next()" % (inner, itemvar, errvar, subject))
        out.append("%sif %s != nil {" % (inner, errvar))
        out.append("%s\treturn nil, %s" % (inner, errvar))
        out.append("%s}" % inner)
        out.append("%sif IsStreamClosed(%s) {" % (inner, itemvar))
        out.append("%s\tbreak" % inner)
        out.append("%s}" % inner)
        if gate is not None:
            where = "%s: on %s" % (comp.get("name"), contract.get("name"))
            okvar = "_revlEventOk%d" % n
            everr = "_revlEventErr%d" % n
            out.append("%s%s, %s := %s.admit(%s, %s)" % (
                inner, okvar, everr, gate, itemvar, _go_string(where)))
            out.append("%sif %s != nil {" % (inner, everr))
            out.append("%s\treturn nil, %s" % (inner, everr))
            out.append("%s}" % inner)
            out.append("%sif !%s {" % (inner, okvar))
            out.append("%s\tcontinue" % inner)
            out.append("%s}" % inner)
            # the validated item decodes into the event's record struct, so the
            # body reads `e.<field>` as an ordinary typed field access. `admit`
            # already proved the shape, so this decode cannot fail on a conforming
            # item; the error return keeps the tier honest if it somehow does.
            decerr = "_revlEventDecodeErr%d" % n
            out.append("%svar %s %s" % (inner, bind, ename))
            out.append("%sif %s := json.Unmarshal([]byte(%s.(string)), &%s); %s != nil {" % (
                inner, decerr, itemvar, bind, decerr))
            out.append("%s\treturn nil, %s" % (inner, decerr))
            out.append("%s}" % inner)
            out.append("%s_ = %s" % (inner, bind))
            # register the item's record type so the body's `e.<field>` accesses
            # resolve against the declared struct (mirrors the `every … in` loop
            # variable binding, keyed by the SOURCE name the field node carries).
            env.var_types[step.get("bind")] = contract.get("name")
        else:
            # go stream items are strings on this tier (the host runtime's buffer
            # is `chan string`), so the delivered `any` is recovered as one. The
            # blank assignment keeps a body that does not read the item from
            # tripping go's declared-and-not-used error.
            out.append("%s%s := %s.(string)" % (inner, bind, itemvar))
            out.append("%s_ = %s" % (inner, bind))
        for inner_step in body:
            _emit_component_step(comp, inner_step, services, env, out,
                                 indent + 1)
        out.append("%s}" % pad)
    elif s == "intercept":
        # handled at load site (metadata); no-op in Apply
        pass
    else:
        raise EmitError("unsupported component step: %r" % (s,))


# --------------------------------------------------------------------------
# keys, realm helper, load helpers
# --------------------------------------------------------------------------

def _emit_keys(ir, out):
    seen = {}
    for comp in ir.get("components", []):
        for name, svc in (comp.get("provides", {}) or {}).items():
            seen[name] = svc
        for name, svc in (comp.get("requires", {}) or {}).items():
            seen.setdefault(name, svc)
    for name, svc in seen.items():
        out.append("var %s = stc.NewKey[%s](%s)" % (_key_var(name), _camel(svc), _go_string(name)))
    if seen:
        out.append("")


def _emit_realm_helper(ir, out):
    # emit only if any component isolates a key or routes one (item 173: a
    # router resolves its worker realms by label through this same interner).
    if not any(c.get("isolate") or c.get("routes") for c in ir.get("components", [])):
        return
    out.append("var (")
    out.append("\t_revlRealmMu sync.Mutex")
    out.append("\t_revlRealmBy = map[string]*stc.Realm{}")
    out.append(")")
    out.append("")
    out.append("// %s interns a realm by name under the root realm so every load" % _realm_helper_name())
    out.append("// site naming the same realm shares the same *stc.Realm (provKey is")
    out.append("// keyed by pointer, not name).")
    out.append("func %s(name string) *stc.Realm {" % _realm_helper_name())
    out.append("\t_revlRealmMu.Lock()")
    out.append("\tdefer _revlRealmMu.Unlock()")
    out.append("\tif r, ok := _revlRealmBy[name]; ok {")
    out.append("\t\treturn r")
    out.append("\t}")
    out.append("\tr := stc.NewRealm(stc.RootRealm(), name)")
    out.append("\t_revlRealmBy[name] = r")
    out.append("\treturn r")
    out.append("}")
    out.append("")


def _emit_load_helpers(ir, out):
    for comp in ir.get("components", []):
        name = comp["name"]
        cname = _camel(name)
        isolate = comp.get("isolate") or {}
        intercept = comp.get("intercept") or {}
        has_config = bool(comp.get("config"))
        if has_config:
            out.append("// Load%s isolates the load-target per the component's realm"
                       " placement, then loads it." % cname)
            out.append("func Load%s(target *stc.Context, cfg %sConfig) *stc.Fiber {" % (cname, cname))
        else:
            out.append("func Load%s(target *stc.Context) *stc.Fiber {" % cname)
        # item 421 F6, the config half: a `Secret[T]` config field is the third
        # declared marking, beside a `Secret[T]` service parameter (the receiver,
        # registered at the head of the provide method) and a `Secret[T]` extern
        # return (the origin). It arrives ONCE, here, and `Load%s` is the single
        # door every path uses — the lifecycle tests and the placement runner's
        # `RevlLoad` alike — so the registration sits here rather than at each
        # read. Without it the go host trace printed an operator-supplied
        # credential verbatim while the py and ts tiers, which register their
        # config values at load, scrubbed it: the same declaration meant
        # different things on different tiers.
        if _SECRET_MODE and has_config:
            secret_fields = [
                "cfg.%s" % _camel(f["name"]) for f in comp.get("config") or []
                if isinstance(f, dict) and f.get("secret")
            ]
            if secret_fields:
                out.append("\trevlMarkSecret(%s)" % ", ".join(secret_fields))
        if isolate or intercept:
            out.append("\tctx := target.Child()")
            for key, realm in isolate.items():
                out.append("\tctx.Isolate(%s, %s(%s))" %
                           (_key_var(key), _realm_helper_name(), _go_string(realm)))
            for key, meta in intercept.items():
                out.append("\tctx.Intercept(%s, %s)" % (_key_var(key), _go_literal(meta)))
            target_ctx = "ctx"
        else:
            target_ctx = "target"
        if has_config:
            out.append("\treturn %s.Load(%s(cfg))" % (target_ctx, cname))
        else:
            out.append("\treturn %s.Load(%s())" % (target_ctx, cname))
        out.append("}")
        out.append("")




def _go_lifecycle_arg(node, payload_surface, env):
    """An Opt payload argument rendered in the payload's Go type.

    `revlEq` compares through `any`, and Go's untyped-constant rule would turn
    a bare `4` into `int` while the Opt payload is `int64` (v3) / `int32`
    (Int32) — DeepEqual would then say the values differ. Pin the literal to
    the payload's Go type instead of letting the `any` context infer it."""
    if isinstance(node, dict) and node.get("kind") == "lit":
        value = node.get("value")
        if isinstance(value, int) and payload_surface in ("Int", "Int32"):
            return "%s(%s)" % (_go_type(payload_surface), value)
        if isinstance(value, float) and payload_surface == "Float":
            return "float64(%s)" % repr(_finite_float(value))
    return _expr(node, env, payload_surface)


def _go_lifecycle_assert(expr, bind_types, env, where):
    """A Go bool expression for a lifecycle `assert` step.

    The cordis-go tier carries Opt only in return position (`(T, bool)`), so a
    `bind == Some(..)` / `bind == None` comparison over an Opt-typed lifecycle
    binding is lowered against the tuple explicitly — `revlEq` on the value
    plus the presence bit. Plain scalar/structural asserts lower through the
    ordinary component expression renderer. Anything else (an Opt-typed
    binding used outside this shape) refuses loudly: the tier cannot express
    it, and a silently-wrong assertion is worse than none."""
    if expr.get("kind") == "var" and bind_types.get(expr.get("name"), "").startswith("Opt["):
        raise EmitError(
            f"{where}: an Opt-typed lifecycle binding can only be asserted "
            f"against `Some(..)` or `None` on the cordis-go tier (Opt is "
            f"return-position only); got {expr!r}")
    if expr.get("kind") != "bin" or expr.get("op") not in ("==", "!=", "===", "!=="):
        return _expr(expr, env)
    op = expr.get("op")
    left, right = expr.get("left"), expr.get("right")
    negate = op in ("!=", "!==")
    if left.get("kind") == "var":
        name = left.get("name")
        surface = bind_types.get(name, "")
        if surface.startswith("Opt["):
            go_bind = _safe_local(name)
            payload = surface[4:-1]
            # `Some(..)` is a call; `None` lowers to a bare var
            if right.get("kind") == "call":
                callee = right.get("callee") or {}
                cname = callee.get("name")
                if cname == "Some":
                    args = right.get("args") or []
                    if len(args) != 1:
                        raise EmitError(f"{where}: `Some(..)` takes exactly one argument")
                    arg = _go_lifecycle_arg(args[0], payload, env)
                    inner = "(%s.ok && revlEq(%s.value, %s))" % (go_bind, go_bind, arg)
                    return "(!(%s))" % inner if negate else inner
            elif right.get("kind") == "var" and right.get("name") == "None":
                inner = "(!%s.ok)" % go_bind
                return "(!(%s))" % inner if negate else inner
            raise EmitError(
                f"{where}: an Opt-typed lifecycle binding can only be asserted "
                f"against `Some(..)` or `None` on the cordis-go tier (Opt is "
                f"return-position only); got {expr!r}")
    return _expr(expr, env)


def _component_config_fields(name, components):
    for comp in components:
        if comp["name"] == name:
            return [(f.get("name"), f.get("type")) for f in (comp.get("config") or [])]
    return []


def _component_has_config(name, components):
    for comp in components:
        if comp["name"] == name:
            return bool(comp.get("config"))
    return False


def _emit_lifecycle_leftover_dispose(out) -> None:
    """Dispose, LIFO, every fiber a lifecycle test loaded and did not unload
    (issue #2505).

    The host resource counter and the clock's timers are package-global, so a
    test that stops before its `unload` steps (a failed `assert`, a failed
    load, a panic recovered since #2481) left its timers and host objects
    counted, and the next test's `assert no_residue` failed on them. py's
    driver disposes what is left in its `finally`
    (backends/python/emit.py `_emit_lifecycle_test`); this is that `finally`.

    It is deferred before the #2481 recover, so it runs after it: the panic is
    already a test failure when teardown starts. Each dispose recovers its own
    panic, as py's `except Exception: pass` does, so a failing teardown
    cannot take the binary down. A fiber that failed to load ends `Failed`,
    not `Gone`, so the wait stops at either.
    """
    out.append("\t_revlLoadOrder := []string{}")
    out.append("\tdefer func() {")
    out.append("\t\tfor _i := len(_revlLoadOrder) - 1; _i >= 0; _i-- {")
    out.append("\t\t\t_f, _ok := _fibers[_revlLoadOrder[_i]]")
    out.append("\t\t\tif !_ok {")
    out.append("\t\t\t\tcontinue")
    out.append("\t\t\t}")
    out.append("\t\t\tdelete(_fibers, _revlLoadOrder[_i])")
    out.append("\t\t\tfunc() {")
    out.append("\t\t\t\tdefer func() { _ = recover() }()")
    out.append("\t\t\t\t_f.Dispose()")
    out.append("\t\t\t\tfor _j := 0; _j < 200 && _f.State() != stc.StateGone && "
               "_f.State() != stc.StateFailed; _j++ {")
    out.append("\t\t\t\t\ttime.Sleep(5 * time.Millisecond)")
    out.append("\t\t\t\t}")
    out.append("\t\t\t}()")
    out.append("\t\t}")
    out.append("\t}()")


def _emit_stc_lifecycle_tests(ir, out) -> None:
    """`lifecycle test` blocks (syntax-2.0 §7.1) as `func TestXxx(t *testing.T)`
    driving the live stc-go runtime (FR-5).

    A lifecycle test is a script over a *live* composition: load components
    into a fresh ``stc.Context`` via the generated ``LoadX`` helpers, call
    through provision keys with typed ``stc.Service`` resolutions (the exact
    read the placement runner's probes use), unload them LIFO, and assert the
    runtime holds nothing. ``assert no_residue`` proves R4 with the registry
    mirror of the ``registry().len() == 0`` shape
    (``len(root.Fibers()) == 0``) and R1 with the host runtime's live-resource
    counter, matching the py reference tier's pairing.
    """
    tests = [t for t in (ir.get("tests") or []) if t.get("lifecycle")]
    if not tests:
        return
    components = ir.get("components") or []
    services = ir.get("services") or {}
    if not services:
        raise EmitError(
            "a lifecycle test loads components and calls through provision "
            "keys, so it needs at least one service in the document to drive; "
            "this document declares none"
        )
    provided: dict[str, str] = {}
    for comp in components:
        for key, svc in (comp.get("provides") or {}).items():
            provided[key] = svc
    method_tables = {sname: (svc.get("methods") or {})
                     for sname, svc in services.items()}
    out.append("// ---- lifecycle tests (docs/syntax-2.0.md §7.1) ----------------")
    out.append("// A `lifecycle test` drives the composition on a live stc-go")
    out.append("// context: load components, call through provision keys, unload")
    out.append("// LIFO, and assert no residue (R4 registry + R1 host resources).")
    out.append("type revlOptPair[T any] struct {")
    out.append("\tvalue T")
    out.append("\tok    bool")
    out.append("}")
    out.append("")
    out.append("func revlEq(a, b any) bool { return reflect.DeepEqual(a, b) }")
    out.append("")
    out.append(_V3_LIST_INDEX_OF_EQ)
    out.append("")
    used: set = set()
    for test in tests:
        tname = _go_v3_test_name(test.get("name") or "lifecycle", used)
        where = "lifecycle test %s" % _go_string(test["name"])
        # `where` is also spliced into Fatalf format strings: a `%` in a test
        # name must not read as a verb (issue #2379).
        where_f = where.replace("%", "%%")
        env = _Env([], [], [])
        bind_types: dict[str, str] = {}
        out.append("func %s(revlT *testing.T) {" % tname)
        out.append("\troot := stc.New()")
        out.append("\t_fibers := map[string]*stc.Fiber{}")
        _emit_lifecycle_leftover_dispose(out)
        # issue #2481: a provide method a driver step calls, or a timer body
        # an `advance` fires, runs on THIS goroutine and outside any `Apply`,
        # so its panic killed the test binary and every later test with it.
        # Recover it into this test's failure, reported like a failed load
        # (the step, then `panic: <v>`) with the go stack after it.
        out.append("\t_revlAt := %s" % _go_string("start"))
        out.append("\tdefer func() {")
        out.append("\t\tif r := recover(); r != nil {")
        out.append('\t\t\trevlT.Fatalf("%%s: %%s: %%v", %s, _revlAt, %s)'
                   % (_go_string(where), _GO_RECOVERED_ERROR))
        out.append("\t\t}")
        out.append("\t}()")
        # item 102: the clock coeffect is package-global; reset it so this
        # test's `advance` steps start from t=0 and see only its own timers,
        # independent of any earlier lifecycle test in the file (mirrors the
        # py/ts tiers' Clock/clockReset at test start).
        if _COMP_NEEDS_JOURNAL:
            # issue #2009: the write journal is package-global like the host
            # resource counter; reset it so this test sees only its own writes.
            out.append("\tRevlJournalReset()")
        if any(s.get("step") == "advance" for s in test.get("body") or []):
            out.append("\tRevlClockReset()")
        for step in test.get("body") or []:
            kind = step.get("step")
            if kind == "load":
                component = step["component"]
                out.append("\t_revlAt = %s" % _go_string("load " + component))
                cname = _camel(component)
                cfg = step.get("config") or {}
                out.append("\t{")
                if _component_has_config(component, components):
                    # issue #2263: a field the step does not name keeps its
                    # declared default, as on py/ts and in RevlLoad. A bare
                    # `CConfig{...}` left it at Go's zero value. One
                    # expression, no new Go local, so a named field's value
                    # still sees every test binding (a `_cfg` local would
                    # shadow a revl binding of that name).
                    default = "Default%sConfig()" % cname
                    if cfg:
                        fields = ", ".join(
                            "%s: %s" % (_camel(fname),
                                        _expr(cfg[fname], env, ftype) if fname in cfg
                                        else "%s.%s" % (default, _camel(fname)))
                            for fname, ftype in _component_config_fields(component, components))
                        default = "%sConfig{%s}" % (cname, fields)
                    sig = "Load%s(root, %s)" % (cname, default)
                else:
                    sig = "Load%s(root)" % cname
                out.append("\t\t_f := %s" % sig)
                # issue #2505: tracked before `Ready`, as py records the plug
                # before `_revl_load_failed`, so a failed load is disposed too.
                out.append("\t\t_fibers[%s] = _f" % _go_string(component))
                out.append("\t\t_revlLoadOrder = append(_revlLoadOrder, %s)"
                           % _go_string(component))
                out.append("\t\tif err := _f.Ready(stdctx.Background()); err != nil {")
                out.append('\t\t\trevlT.Fatalf("%%s: %%v", %s, err)'
                           % _go_string(where + ": load " + component))
                out.append("\t\t}")
                out.append("\t}")
            elif kind == "unload":
                component = step["component"]
                out.append("\t_revlAt = %s" % _go_string("unload " + component))
                out.append("\tif _f, _ok := _fibers[%s]; _ok {" % _go_string(component))
                out.append("\t\t_f.Dispose()")
                out.append("\t\t// disposal is orchestrated asynchronously; a")
                out.append("\t\t// reload must not collide with the old fiber's")
                out.append("\t\t// provisions, so wait for it to be Gone")
                out.append("\t\tfor i := 0; i < 200 && _f.State() != stc.StateGone; i++ {")
                out.append("\t\t\ttime.Sleep(5 * time.Millisecond)")
                out.append("\t\t}")
                out.append("\t\tdelete(_fibers, %s)" % _go_string(component))
                out.append("\t}")
            elif kind == "call":
                key = step["key"]
                service = provided.get(key)
                if service is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: no provider for key {key!r}")
                method = (method_tables.get(service) or {}).get(step["method"])
                if method is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: unknown method {step['method']!r}")
                bind = step.get("bind")
                ret_surface = method.get("returns")
                params = method.get("params") or []
                args = ", ".join(
                    _expr(a, env, params[i].get("type") if i < len(params) else None)
                    for i, a in enumerate(step.get("args") or []))
                mcall = "(_svc).%s(%s)" % (_camel(step["method"]), args)
                out.append("\t_revlAt = %s" % _go_string("call %s.%s" % (key, step["method"])))
                if bind is not None and str(ret_surface or "").startswith("Opt["):
                    payload = ret_surface[4:-1]
                    go_payload = _go_type(payload)
                    bind_types[bind] = ret_surface
                    env.var_types[bind] = ret_surface
                    # the binding outlives the resolution block, so it is
                    # declared before it (a revl binding is test-scoped)
                    out.append("\tvar %s revlOptPair[%s]" % (_safe_local(bind), go_payload))
                    out.append("\t{")
                    out.append("\t\t_svc, _err := stc.Service[%s](root, %s)" %
                               (_camel(service), _key_var(key)))
                    out.append("\t\tif _err != nil {")
                    out.append('\t\t\trevlT.Fatalf("%%s: %%v", %s, _err)'
                               % _go_string(where + ": " + key + " is ACTIVE (R2)"))
                    out.append("\t\t}")
                    out.append("\t\t_r, _ok := %s" % mcall)
                    out.append("\t\t%s = revlOptPair[%s]{value: _r, ok: _ok}"
                               % (_safe_local(bind), go_payload))
                    out.append("\t}")
                elif bind is not None:
                    bind_types[bind] = ret_surface or ""
                    env.var_types[bind] = ret_surface
                    go_bind = _go_type(ret_surface) if ret_surface else ""
                    out.append("\tvar %s %s" % (_safe_local(bind), go_bind))
                    out.append("\t{")
                    out.append("\t\t_svc, _err := stc.Service[%s](root, %s)" %
                               (_camel(service), _key_var(key)))
                    out.append("\t\tif _err != nil {")
                    out.append('\t\t\trevlT.Fatalf("%%s: %%v", %s, _err)'
                               % _go_string(where + ": " + key + " is ACTIVE (R2)"))
                    out.append("\t\t}")
                    out.append("\t\t%s = %s" % (_safe_local(bind), mcall))
                    out.append("\t}")
                else:
                    out.append("\t{")
                    out.append("\t\t_svc, _err := stc.Service[%s](root, %s)" %
                               (_camel(service), _key_var(key)))
                    out.append("\t\tif _err != nil {")
                    out.append('\t\t\trevlT.Fatalf("%%s: %%v", %s, _err)'
                               % _go_string(where + ": " + key + " is ACTIVE (R2)"))
                    out.append("\t\t}")
                    if ret_surface:
                        out.append("\t\t_ = %s" % mcall)
                    else:
                        out.append("\t\t%s" % mcall)
                    out.append("\t}")
            elif kind == "assert":
                out.append("\t_revlAt = %s" % _go_string("assert"))
                out.append("\tif !(%s) {" % _go_lifecycle_assert(
                    step["expr"], bind_types, env, where))
                out.append("\t\trevlT.Fatalf(%s)" % _go_string(where_f + ": assertion failed"))
                out.append("\t}")
            elif kind == "assert_no_residue":
                out.append("\t_revlAt = %s" % _go_string("assert no_residue"))
                out.append("\t// R4 + R1: the composition must leave the live")
                out.append("\t// runtime holding nothing — the orchestrator reaps")
                out.append("\t// disposed fibers asynchronously, so poll briefly.")
                out.append("\tfor i := 0; i < 200; i++ {")
                out.append("\t\tif len(root.Fibers()) == 0 && revlHostLive() == 0 {")
                out.append("\t\t\tbreak")
                out.append("\t\t}")
                out.append("\t\ttime.Sleep(5 * time.Millisecond)")
                out.append("\t}")
                out.append("\tif !(len(root.Fibers()) == 0 && revlHostLive() == 0) {")
                out.append("\t\trevlT.Fatalf(%s, len(root.Fibers()), revlHostLive())"
                           % _go_string(where_f + ": residue — %d fiber(s), %d host resource(s) (R4/R1)"))
                out.append("\t}")
                # issue #2009: R4's host-MAP half. The two counters above prove
                # every host object was RELEASED; they cannot see whether a
                # release left the object's contents the way the bracket found
                # them, so an `undo` that destroys an entry another bracketed
                # write put there passed silently. The write journal is what
                # sees it (py `_judge_journal`, backends/python/runtime.py:7428;
                # the py fold's `NotReversed`).
                out.append("\tif misses := RevlJournalMisses(); len(misses) > 0 {")
                out.append("\t\trevlT.Fatalf(%s, len(misses), misses)"
                           % _go_string(where_f + ": residue — %d un-reversed host-map write(s) (R4): %v"))
                out.append("\t}")
            elif kind == "advance":
                # item 102: drive the clock coeffect forward (go has the same
                # deterministic Clock as py/ts). A firing is a timeline step, so
                # any due timer bodies run synchronously inside RevlClockAdvance
                # before the next statement observes their effect
                # (docs/time-coeffect.md §advance).
                out.append("\t_revlAt = %s" % _go_string("advance %dms" % int(step["ms"])))
                out.append("\tRevlClockAdvance(%d)" % int(step["ms"]))
            else:  # pragma: no cover — the lowerer emits nothing else
                raise EmitError(f"{where}: unknown lifecycle step {kind!r}")
        out.append("}")
        out.append("")

# --------------------------------------------------------------------------
# instance-parametric spawn (docs/design-v2-instances.md, phase 1)
# --------------------------------------------------------------------------

def _iter_spawn_nodes(ir):
    """Yield every `spawn` acquire node in the document (a `let-effect` step's
    acquire whose kind is "spawn")."""
    for comp in ir.get("components", []):
        for step in comp.get("body", []) or []:
            if step.get("step") == "let-effect":
                acq = step.get("acquire") or {}
                if acq.get("kind") == "spawn":
                    yield acq


def _uses_spawn(ir) -> bool:
    return next(_iter_spawn_nodes(ir), None) is not None


def _spawn_targets(ir):
    """Ordered map target-name -> {"has_config", "realm_keys"} for every
    component spawned in the document. `realm_keys` is the sorted list of keys
    the target provides, each isolated into a fresh local realm at spawn time
    (carried on the spawn node as `realms`)."""
    by_name = {c["name"]: c for c in ir.get("components", [])}
    targets: dict[str, dict] = {}
    for acq in _iter_spawn_nodes(ir):
        name = acq.get("component")
        if name in targets:
            continue
        decl = by_name.get(name, {})
        targets[name] = {
            "has_config": bool(decl.get("config")),
            "realm_keys": list(acq.get("realms") or []),
        }
    return targets


def _emit_spawn_support(ir, out):
    """Emit the `RevlSpawnHandle` type and one `revlSpawn<Target>` helper per
    spawned component. Emitted only when the document spawns, so non-spawning
    programs stay byte-identical."""
    if not _uses_spawn(ir):
        return
    out.append("// ---- instance-parametric spawn (docs/design-v2-instances.md) ----------")
    out.append("// A live spawned-component instance. The instance is a CHILD FIBER of its")
    out.append("// spawner — its own nested teardown scope. Dispose() unloads that fiber,")
    out.append("// running the instance's LIFO teardown NOW, independent of the spawner, so")
    out.append("// a request-scoped instance is reclaimed when the request ends and is never")
    out.append("// deferred to the component's teardown. Dispose is idempotent (the fiber is")
    out.append("// taken once), so the spawner's own undo — w.dispose() — is a harmless no-op")
    out.append("// once the instance is already gone: an un-disposed instance still cannot")
    out.append("// outlive its spawner, but a disposed one is reclaimed early.")
    out.append("type RevlSpawnHandle struct {")
    out.append("\tmu    sync.Mutex")
    out.append("\tfiber *stc.Fiber")
    out.append("\tctx   *stc.Context")
    out.append("}")
    out.append("")
    out.append("func newRevlSpawnHandle(fiber *stc.Fiber, ctx *stc.Context) *RevlSpawnHandle {")
    out.append("\treturn &RevlSpawnHandle{fiber: fiber, ctx: ctx}")
    out.append("}")
    out.append("")
    out.append("// Dispose unloads the instance's fiber (its LIFO teardown). Idempotent.")
    out.append("func (h *RevlSpawnHandle) Dispose() error {")
    out.append("\th.mu.Lock()")
    out.append("\tf := h.fiber")
    out.append("\th.fiber = nil")
    out.append("\th.mu.Unlock()")
    out.append("\tif f != nil {")
    out.append("\t\tf.Dispose()")
    out.append("\t}")
    out.append("\treturn nil")
    out.append("}")
    out.append("")
    out.append("// Ctx exposes the instance's own isolated context, so its spawner (the sole")
    out.append("// holder of this handle) can resolve a provision the instance published in")
    out.append("// its private local realm. A sibling, isolated into a different local realm,")
    out.append("// cannot reach it — supervision-tree addressing.")
    out.append("func (h *RevlSpawnHandle) Ctx() *stc.Context {")
    out.append("\th.mu.Lock()")
    out.append("\tdefer h.mu.Unlock()")
    out.append("\t// the instance's provision lives in the FIBER's live context (set at")
    out.append("\t// async load, replaced on inertial reload), not the pre-load child ctx")
    out.append("\t// the handle was constructed with — resolve through the fiber so the")
    out.append("\t// accessor reads the instance's own realm, exactly like the py")
    out.append("\t// reference's SpawnHandle.get (docs/design-v2-instances.md).")
    out.append("\tif h.fiber != nil {")
    out.append("\t\tif c := h.fiber.Context(); c != nil {")
    out.append("\t\t\treturn c")
    out.append("\t\t}")
    out.append("\t}")
    out.append("\treturn h.ctx")
    out.append("}")
    out.append("")
    out.append("// Fiber exposes the live fiber (nil once disposed) for lifecycle assertions.")
    out.append("func (h *RevlSpawnHandle) Fiber() *stc.Fiber {")
    out.append("\th.mu.Lock()")
    out.append("\tdefer h.mu.Unlock()")
    out.append("\treturn h.fiber")
    out.append("}")
    out.append("")
    for name, info in _spawn_targets(ir).items():
        cname = _camel(name)
        keys = info["realm_keys"]
        if info["has_config"]:
            sig = "func revlSpawn%s(parent *stc.Context, cfg %sConfig) *RevlSpawnHandle {" % (cname, cname)
        else:
            sig = "func revlSpawn%s(parent *stc.Context) *RevlSpawnHandle {" % cname
        out.append("// revlSpawn%s plugs a fresh %s instance as a CHILD FIBER of the" % (cname, cname))
        out.append("// spawner, each provided key isolated into its OWN fresh local realm — a")
        out.append("// distinct *stc.Realm per call, so two instances never collide on a")
        out.append("// provision (disjoint by construction, no label). The handle it returns")
        out.append("// reclaims exactly this instance on Dispose().")
        out.append(sig)
        out.append("\tchild := parent.Child()")
        for key in keys:
            out.append("\tchild.Isolate(%s, stc.NewRealm(stc.RootRealm(), %s))" %
                       (_key_var(key), _go_string("spawn:%s:%s" % (name, key))))
        if info["has_config"]:
            out.append("\tfiber := child.Load(%s(cfg))" % cname)
        else:
            out.append("\tfiber := child.Load(%s())" % cname)
        out.append("\t// stc-go loads asynchronously: the instance is 'live' (its provisions")
        out.append("\t// resolvable) only once its fiber is Active. Wait for that here so the")
        out.append("\t// handle the spawner binds is a live instance — the accessor's")
        out.append("\t// s.<key>.method() reads through it without racing the async load")
        out.append("\t// (matches the reference tier's synchronous spawn semantics).")
        out.append("\tif err := fiber.Ready(stdctx.Background()); err != nil {")
        out.append("\t\tpanic(\"revl: spawned instance \" + %s + \" failed to activate: \" + err.Error())" % _go_string(name))
        out.append("\t}")
        out.append("\treturn newRevlSpawnHandle(fiber, child)")
        out.append("}")
        out.append("")


def _go_literal(v) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, str):
        return _go_string(v)
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return repr(v)
    if isinstance(v, list):
        return "[]any{%s}" % ", ".join(_go_literal(x) for x in v)
    if isinstance(v, dict):
        return "map[string]any{%s}" % ", ".join(
            "%s: %s" % (_go_string(k), _go_literal(val)) for k, val in v.items())
    return "nil"


# --------------------------------------------------------------------------
# module header + host runtime
# --------------------------------------------------------------------------

def _host_runtime() -> str:
    """The emitted host runtime, with the Int width matched to the mode.

    ir_version 1/2 components keep `int` (the frozen scenarios, byte-for-byte);
    a v3-mode document converges on `int64` so the host Pool's Int positions
    type-check against v3 component bodies (whose Int is int64). Before this,
    a v3 document whose component opens a Pool or executes a statement failed
    to compile: `PoolOpen(config.url, config.pool_size)` passed an int64 into
    an `int` parameter (docs/conformance.md; surfaced by FR-5's lifecycle
    tests on the go tier).

    In v3 PLACEMENT mode, a declared record whose name collides with a legacy
    host-runtime type (Row/Map/Pool) renames the host side to `Revl<Name>`;
    the component codegen resolves the same host names through
    `_host_type_of_acquire`, so both sides agree (the collision is the go
    mirror of the rename java applies to a `double` function, docs/backend-
    ir-v3.md §v3 — a type name the host already owns)."""
    int_ty = "int64" if _V3_MODE else "int"
    src = _HOST_RUNTIME.replace("@INT@", int_ty)
    # item 421 F6: the confidentiality funnel, present only for a document that
    # actually declares a `Secret[T]`. Both substitutions collapse to nothing
    # otherwise, so a secret-free document emits byte-identically.
    src = src.replace("@SECRET_PREAMBLE@",
                      _SECRET_PREAMBLE if _SECRET_MODE else "")
    src = src.replace("@SECRET_SCRUB@", _SECRET_SCRUB if _SECRET_MODE else "")
    src = src.replace("@SECRET_RESET@", _SECRET_RESET if _SECRET_MODE else "")
    # issue #2009: the host-map write journal and its seams into `Map`, filled
    # only for a document that can read it (`_JOURNAL_MODE`). Substituted
    # BEFORE the collision rename below so a `RevlMap` document renames the
    # journal's `*Map[V]` receivers along with the type they hang off.
    for token, off_text, on_text in _JOURNAL_SLOTS:
        src = src.replace(token, on_text if _JOURNAL_MODE else off_text)
    if _V3_TYPED_COMPONENTS:
        for name in _HOST_RUNTIME_RENAMES:
            if name not in _V3_TYPES:
                continue
            if name == "Row":
                # issue #1356. `Row` is not a type with behaviour, it is a
                # bare ALIAS naming the shape a query answers, and the stub's
                # `Query` reads nothing out of it and returns nil. Renaming it
                # to `RevlRow` made the host answer `[]RevlRow` where the
                # provide method that declares `-> List[Row]` over the same
                # call returns `[]Row`, and the package did not build, for
                # ten of the sixteen carried documents this issue counts.
                #
                # A document that declares `type Row = { .. }` is saying what
                # its pool answers with, and the frontend leaves a host verb's
                # RESULT opaque on purpose (src/revl/typecheck.py, the
                # `_HOST_ARG_SIG` header), so nothing contradicts it. Drop the
                # alias and let `Query` answer the declared record. The stub
                # still answers no rows, so only the TYPE moves.
                src = src.replace(
                    "// Row is a query result row.\ntype Row = map[string]string\n",
                    "")
                continue
            src = re.sub(r"\b%s\b" % name, "Revl" + name, src)
    return src


def _needs_sync(ir) -> bool:
    return any(c.get("isolate") for c in ir.get("components", [])) or True


# Legacy host-runtime type names a v3 typed-core document may declare as a
# record. Placement mode renames the HOST side to `Revl<Name>` so the declared
# record struct keeps its name (see _host_runtime / _host_type_of_acquire).
_HOST_RUNTIME_RENAMES = ("Row", "Map", "Pool")


# The host families whose CONSTRUCTOR is spelled `<Root>.<verb>(..)` in source
# (`src/revl/lower.py::_HOST_CALLABLES`). In a component position the frontend
# lowers that to a `host` IR node, which `_expr` renders as the free function
# `PoolOpen(..)`. In a plain top-level `fn` it stays an ordinary `call` on a
# `field` of a `var`, so the pure renderer used to print the source spelling
# `Pool.Open(..)`, a method Go's host runtime does not declare (issue #1356).
_V3_HOST_ROOTS = frozenset({"Map", "Pool", "Job", "Stream"})


# item 421 F6: the go tier's confidentiality funnel, the peer of
# backends/python/confidential.py and backends/typescript/runtime.ts.
#
# A `Secret[T]` declaration authorises disclosure TO THE DECLARED RECEIVER. It
# does not authorise the host trace to keep a copy: `hostRecord` interpolates a
# `pool.query` / `pool.execute` sql and a stream item straight into `_hostLog`,
# which `HostMarks` hands to anything embedding this package.
#
# The scrub sits at `hostRecord`, the ONE choke point every event passes
# through, not at each call site: an event is a string already interpolated
# into, so a value funnel cannot reach it, and per-printer redaction is the
# discipline this funnel exists to replace. The match is EXACT against the
# values a declared marking registered, never a pattern.
#
# The whole block is emitted ONLY for a document that actually declares a
# `Secret[T]` somewhere (`_SECRET_MODE`), so every existing golden — none of
# which declares one — stays byte-identical.
_SECRET_PREAMBLE = r"""// ---- declared Secret[T] confidentiality (item 421 F6) -----------------
//
// A declared marking registers its value here, at both ends: revlMarkSecret at
// the head of a provide method that declares a Secret[T] parameter (the
// receiver), revlSecretResult around an extern whose declared return was
// Secret[T] (the origin, where the value enters the value world). hostRecord
// then scrubs it out of every trace event, so a sink added later reads an
// already-redacted line.

// RevlRedactedSecret must equal confidential.REDACTED on the py tier: a
// polyglot composition redacts to the SAME marker whichever tier wrote the line.
const RevlRedactedSecret = "<redacted:secret>"

// A remembered value has to be long enough that an exact match means something.
// Below this it is a coin flip against ordinary trace data ("", "1", "ok"), and
// blanket-erasing those would gut the trace for no confidentiality gain. Same
// bound as the py tier's _MIN_MARKABLE.
const revlMinMarkable = 4

var _revlSecretMu sync.Mutex

// Longest first, so a needle containing another leaves no tail behind.
var _revlSecretValues []string

// revlRenderings is every face one string value wears inside host text (item
// 421 F6(d)).
//
// The match in revlRedactText is EXACT, and the text it runs over has already
// been RENDERED. A value that holds a quote, a backslash or a control character
// comes back ESCAPED from any encoder this tier renders it with — the runner's
// probe channel writes a container with `json.Marshal` before the line reaches
// the funnel, and the seam wire escapes the same way — so the raw bytes match
// nothing there, and a `Secret[Str]` holding such a value crossed verbatim
// while the identical value without the quote was scrubbed everywhere.
// Registering the encoder's body closes that.
//
// Derived from `json.Marshal` itself rather than restating its escape table, so
// the face cannot drift from the encoder that writes it. `encoding/json` quotes
// the result, hence the slice.
func revlRenderings(text string) []string {
	faces := []string{text}
	if encoded, err := json.Marshal(text); err == nil && len(encoded) >= 2 {
		if body := string(encoded[1 : len(encoded)-1]); body != text {
			faces = append(faces, body)
		}
	}
	return faces
}

// revlRememberSecret registers a declared-Secret value (item 421 F6, and the
// F6(e) follow-up below).
//
// Stringifying the value ONCE and registering the faces of that string is the
// whole story for a scalar — `%v` of a string IS the string. It is not the
// whole story for a container. The trace sink renders one with `%v` (`[a b]`),
// while the probe channel, the seam wire and the durable WAL all marshal the
// VALUE, so the same `Secret[List[Str]]` wears `["a","b"]` in the text they
// write and neither the raw face nor the json face of the `%v` string matches
// it: the value crossed verbatim. `Secret[Bytes]` is further apart still, `%v`
// writing `[104 101 …]` where `json.Marshal` writes base64.
//
// The py tier, which defines these semantics, walks a container for exactly
// this reason (`confidential._needles`); `revlRegisterValue` walks it the same
// way and adds the value's OWN json body beside the display form's.
func revlRememberSecret(v any) {
	rv := reflect.ValueOf(v)
	if revlIsContainer(rv) {
		// item 421 F6(e): a container's faces are the ones the loop below cannot
		// derive, because the sinks that matter marshal the value instead of
		// printing it — the json the probe channel, the seam wire and the
		// durable WAL write, and the leaves a host body can interpolate on their
		// own. The walk produces all of them, and it can tell a value that
		// re-enters itself from one that does not. `%v` cannot: `fmt`'s own walk
		// is unbounded, so `fmt.Sprintf("%v", v)` on a self-referential map is a
		// `fatal error: stack overflow` that no `recover` intercepts, and a `@go`
		// body is verbatim go, so `m := map[string]any{}; m["self"] = m` reaches
		// here from admitted source. The walk bounds each rendering it registers
		// on that rendering's own raw text, the bound the py tier applies to each
		// needle.
		revlRegisterValue(rv, map[revlWalkKey]bool{})
		return
	}
	text := fmt.Sprintf("%v", v)
	if len(text) < revlMinMarkable {
		return
	}
	// The bound gates the RAW value only: an escape can only ever expand, so a
	// value that cleared it clears it in every escaped face too.
	for _, face := range revlRenderings(text) {
		revlRegisterFace(face)
	}
}

// revlIsContainer reports whether `%v` of a value is Go's debug rendering
// rather than the value's own text — true for a slice, an array, a map and a
// struct, the shapes whose faces the loop above cannot derive because the
// sinks that matter marshal them instead of printing them.
func revlIsContainer(rv reflect.Value) bool {
	switch rv.Kind() {
	case reflect.Interface, reflect.Pointer:
		if rv.IsNil() {
			return false
		}
		return revlIsContainer(rv.Elem())
	case reflect.Slice, reflect.Array, reflect.Map, reflect.Struct:
		return true
	}
	return false
}

// revlWalkKey identifies one container on the walk, so a value that re-enters
// itself can be recognised. Pointer identity and not equality: two equal-but-
// distinct nodes are two nodes and both have leaves to register, and hashing a
// container to test membership is the work this walk exists to avoid. The walk
// holds the value alive, so its address cannot be recycled underneath it.
type revlWalkKey struct {
	ptr uintptr
	typ reflect.Type
}

// revlWalkKeyOf is the identity of a container, when it has one. Arrays and
// structs are values: they cannot close a cycle by themselves, and every cycle
// through one of them passes through a pointer, a map or a slice. A slice's
// Pointer is the address of its first element, so two windows onto one backing
// array share a key; that is only reachable when one genuinely contains the
// other, which is the cycle the key exists to catch.
func revlWalkKeyOf(rv reflect.Value) (revlWalkKey, bool) {
	switch rv.Kind() {
	case reflect.Pointer, reflect.Map:
		if rv.IsNil() {
			return revlWalkKey{}, false
		}
		return revlWalkKey{rv.Pointer(), rv.Type()}, true
	case reflect.Slice:
		if rv.IsNil() {
			return revlWalkKey{}, false
		}
		return revlWalkKey{rv.Pointer(), rv.Type()}, true
	}
	return revlWalkKey{}, false
}

// revlRegisterValue registers every face of one value and of everything inside
// it. Each rendering is bounded on its own raw text — exactly as the py tier
// bounds each needle — so a container of short leaves contributes no short
// needle.
//
// The walk is bounded by the PATH it is on, not by a depth. The bound used to
// be `depth > 8`, and a depth cap is a confidentiality regression in exactly
// the walk that exists to prevent one: a `Map[Str, Any]` spends two frames per
// level — the map, then the interface holding the next one — so the fourth
// level put its leaf past the cap, the leaf was never registered as its own
// text, and `revlRedactText` left it verbatim in every sink while the composite
// renderings above it matched nothing. A back-edge can only lead to a node the
// walk is already inside, so a path set terminates on a cycle and still reaches
// every leaf of every legal value.
//
// The result says whether the subtree below this node closes a cycle. A cyclic
// container has no finite `%v`, and `fmt`'s own walk is unbounded, so rendering
// one is a `fatal error: stack overflow` that no `recover` can intercept. An
// ANCESTOR of a cycle has the same problem, which is why the flag is propagated
// rather than handled where it is found.
func revlRegisterValue(rv reflect.Value, seen map[revlWalkKey]bool) bool {
	if !rv.IsValid() {
		return false
	}
	switch rv.Kind() {
	case reflect.Interface, reflect.Pointer:
		if rv.IsNil() {
			return false
		}
		if key, ok := revlWalkKeyOf(rv); ok {
			if seen[key] {
				return true
			}
			seen[key] = true
			defer delete(seen, key)
		}
		return revlRegisterValue(rv.Elem(), seen)
	case reflect.Slice:
		if rv.IsNil() {
			return false
		}
		if rv.Type().Elem().Kind() == reflect.Uint8 {
			// Bytes. The decoded text is what a sink that prints the payload
			// writes, and it is the one form `%v` never produces here; the
			// value's own json face below is the base64 the wire carries, so
			// both are registered.
			decoded := make([]byte, 0, rv.Len())
			for i := 0; i < rv.Len(); i++ {
				decoded = append(decoded, byte(rv.Index(i).Uint()))
			}
			revlRegisterText(string(decoded))
			break
		}
		fallthrough
	case reflect.Array:
		if key, ok := revlWalkKeyOf(rv); ok {
			if seen[key] {
				return true
			}
			seen[key] = true
			defer delete(seen, key)
		}
		cyclic := false
		for i := 0; i < rv.Len(); i++ {
			if revlRegisterValue(rv.Index(i), seen) {
				cyclic = true
			}
		}
		if cyclic {
			return true
		}
	case reflect.Map:
		if rv.IsNil() {
			return false
		}
		if key, ok := revlWalkKeyOf(rv); ok {
			if seen[key] {
				return true
			}
			seen[key] = true
			defer delete(seen, key)
		}
		cyclic := false
		iter := rv.MapRange()
		for iter.Next() {
			// The KEYS are registered too. The values-only rule this loop used
			// to carry cited the record rule -- "a record's KEYS are field
			// names the author wrote, not the caller's data" -- but a record is
			// a `reflect.Struct` and takes the branch below, which reads
			// `rv.Field(i)` and so skips its field names by construction. A
			// revl `Map` is not a record: its keys ARE the caller's data, and a
			// key the caller chose is as confidential as the value it maps to.
			if revlRegisterValue(iter.Key(), seen) {
				cyclic = true
			}
			if revlRegisterValue(iter.Value(), seen) {
				cyclic = true
			}
		}
		if cyclic {
			return true
		}
	case reflect.Struct:
		cyclic := false
		for i := 0; i < rv.NumField(); i++ {
			if field := rv.Field(i); field.CanInterface() {
				if revlRegisterValue(field, seen) {
					cyclic = true
				}
			}
		}
		if cyclic {
			return true
		}
	}
	if !rv.CanInterface() {
		return false
	}
	// The display form, which is what a trace line interpolating this value
	// prints...
	revlRegisterText(fmt.Sprintf("%v", rv.Interface()))
	// ...and the value's OWN json body, which is what the probe channel, the
	// seam wire and the durable WAL write. The two differ for a container, and
	// registering only the first is the gap F6(e) closed.
	if encoded, err := json.Marshal(rv.Interface()); err == nil && len(encoded) >= 2 {
		revlRegisterText(string(encoded[1 : len(encoded)-1]))
	}
	return false
}

// revlRegisterText applies the markable bound and registers every face of one
// rendering, the same bound-then-render order as revlRememberSecret.
func revlRegisterText(text string) {
	if len(text) < revlMinMarkable {
		return
	}
	for _, face := range revlRenderings(text) {
		revlRegisterFace(face)
	}
}

// revlRegisterFace adds one face, longest first so a needle containing another
// leaves no tail behind.
func revlRegisterFace(face string) {
	_revlSecretMu.Lock()
	defer _revlSecretMu.Unlock()
	if !slices.Contains(_revlSecretValues, face) {
		_revlSecretValues = append(_revlSecretValues, face)
	}
	slices.SortFunc(_revlSecretValues, func(a, b string) int { return len(b) - len(a) })
}

// revlMarkSecret registers each declared-Secret value (the receiver end).
func revlMarkSecret(values ...any) {
	for _, v := range values {
		revlRememberSecret(v)
	}
}

// revlSecretResult registers a declared-Secret return and hands it back
// unchanged, so a call site wraps with no change in meaning (the origin end).
func revlSecretResult[T any](v T) T {
	revlRememberSecret(v)
	return v
}

// revlRedactText replaces every registered secret in free-form host text.
func revlRedactText(text string) string {
	_revlSecretMu.Lock()
	defer _revlSecretMu.Unlock()
	for _, needle := range _revlSecretValues {
		if needle != "" && strings.Contains(text, needle) {
			text = strings.ReplaceAll(text, needle, RevlRedactedSecret)
		}
	}
	return text
}

// RevlForgetSecrets drops every remembered value (test isolation).
func RevlForgetSecrets() {
	_revlSecretMu.Lock()
	_revlSecretValues = nil
	_revlSecretMu.Unlock()
}

"""

_SECRET_SCRUB = "\top = revlRedactText(op)\n"

_SECRET_RESET = "\tRevlForgetSecrets()\n"

# True when this document declares a `Secret[T]` anywhere the emitter can see
# it: a service-method parameter, an extern return, or a component config
# field. Off by default, so a secret-free document emits byte-identically.
_SECRET_MODE = False


def _declares_secret(ir: dict) -> bool:
    """Does this IR carry a surviving `Secret[T]` marking?

    `taint.py` strips the qualifier before lowering, so the markings ARE the
    declaration: `params[i]["secret"]` on a service method (the receiver),
    `secret_return` on an extern (the origin) and `secret` on a config field.
    """
    for service in (ir.get("services") or {}).values():
        for method in (service.get("methods") or {}).values():
            for param in method.get("params") or []:
                if isinstance(param, dict) and param.get("secret"):
                    return True
    for ext in ir.get("externs") or []:
        if ext.get("secret_return"):
            return True
        for param in ext.get("params") or []:
            if isinstance(param, dict) and param.get("secret"):
                return True
    for comp in ir.get("components") or []:
        for field in comp.get("config") or []:
            if isinstance(field, dict) and field.get("secret"):
                return True
    return False


_HOST_RUNTIME = r'''// ---- host runtime (minimal, recording) --------------------------------

// R1 live-resource accounting (docs/backend-ir.md §Required semantics, the
// same pairing the py reference tier's `assert no_residue` checks): every host
// object acquired must be released by its `undo`, or the lifecycle
// `assert no_residue` fails. The counter is package-wide, so it is per-test
// and cross-test safe: a clean test returns to zero.
var _revlLiveMu sync.Mutex
var _revlLiveHostResources int

func revlHostAcquire() { _revlLiveMu.Lock(); _revlLiveHostResources++; _revlLiveMu.Unlock() }
func revlHostRelease() { _revlLiveMu.Lock(); _revlLiveHostResources--; _revlLiveMu.Unlock() }
func revlHostLive() int {
	_revlLiveMu.Lock()
	defer _revlLiveMu.Unlock()
	return _revlLiveHostResources
}
// A deterministic in-memory stand-in for revl host objects, instrumented so
// scenarios can assert the exact effect/undo order of emitted code.

var _hostMu sync.Mutex
var _hostLog []string

@SECRET_PREAMBLE@func hostRecord(op string) {
@SECRET_SCRUB@	_hostMu.Lock()
	_hostLog = append(_hostLog, op)
	_hostMu.Unlock()
}

// HostMarks returns an ordered snapshot of host operations.
func HostMarks() []string {
	_hostMu.Lock()
	defer _hostMu.Unlock()
	out := make([]string, len(_hostLog))
	copy(out, _hostLog)
	return out
}

// HostReset clears the host op log (call between scenarios).
func HostReset() {
	_hostMu.Lock()
	_hostLog = nil
	_hostMu.Unlock()
@SECRET_RESET@}

// Row is a query result row.
type Row = map[string]string

// Pool is a deterministic in-memory connection pool.
type Pool struct {
	url  string
	size @INT@
}

func PoolOpen(url string, size @INT@) *Pool {
	hostRecord("pool.open")
	revlHostAcquire()
	return &Pool{url: url, size: size}
}
func (p *Pool) Close()               { hostRecord("pool.close"); revlHostRelease() }
func (p *Pool) Query(sql string) []Row {
	hostRecord("pool.query:" + sql)
	return nil
}
func (p *Pool) Execute(sql string) @INT@ {
	hostRecord("pool.execute:" + sql)
	return 0
}

@JOURNAL@
// Map is a thread-safe map with Str keys. The value type is generic — each
// site's `Map.new()` pins `V` from how the map is used (FR-4: a revl
// `Map[Str, Int]` counter or `Map[Str, List[Msg]]` ledger, not only String),
// mirroring backends/rust/emit.py's `struct Map<V>`. Emit instantiates it at
// the acquisition (`MapNew[int64]()`), so the boundary carries the declared
// value type and Insert/Get type-check against the component's real values.
type Map[V any] struct {
	mu sync.Mutex
	m  map[string]V
	@JOURNAL_FIELDS@
}

func MapNew[V any]() *Map[V] {
	hostRecord("map.new")
	revlHostAcquire()
	return &Map[V]{m: map[string]V{}}
}
@JOURNAL_DROP@
func (m *Map[V]) Insert(k string, v V) {
	@JOURNAL_INSERT@
	m.mu.Lock()
	m.m[k] = v
	m.mu.Unlock()
}

// InsertIfAbsent is the atomic compare-and-set (item 397). The per-op mutex is
// held across BOTH the membership test AND the insert, so the whole CAS is one
// critical section: no concurrent caller can witness the probe and the write as
// separable steps. Returns whether it inserted; a false (key already present)
// leaves the existing value untouched. Under N concurrent callers on one map,
// exactly one receives true.
func (m *Map[V]) InsertIfAbsent(k string, v V) bool {
	@JOURNAL_INSERT_IF_ABSENT@
	m.mu.Lock()
	defer m.mu.Unlock()
	if _, ok := m.m[k]; ok {
		return false
	}
	m.m[k] = v
	return true
}
func (m *Map[V]) Remove(k string) {
	@JOURNAL_REMOVE@
	m.mu.Lock()
	delete(m.m, k)
	m.mu.Unlock()
}
func (m *Map[V]) Get(k string) (V, bool) {
	m.mu.Lock()
	defer m.mu.Unlock()
	v, ok := m.m[k]
	return v, ok
}

// Iteration surface (docs/stdlib-2.0.md §Map): the checker promises
// `size()`/`keys()` on a host `Map.new()` receiver too, and emit lowers both
// as method calls on this object. `Size` is the entry count as the tier's
// revl Int (@INT@, matching the service-method return type); `Keys`
// yields the keys in ascending canonical Str order (UTF-8 byte lexicographic —
// go string < is exactly code-point order, and slices.Sort on []string orders
// by <, so the order is identical to the insertion sort this replaced, as it
// is in revlMapKeys). keys() IS the Map iteration surface, so this sits on
// every map traversal: O(n log n), not O(n^2) (item 434 (h)). Both are
// read-only queries, no host trace — like Get.
func (m *Map[V]) Size() @INT@ {
	m.mu.Lock()
	defer m.mu.Unlock()
	return @INT@(len(m.m))
}
func (m *Map[V]) Keys() []string {
	m.mu.Lock()
	ks := make([]string, 0, len(m.m))
	for k := range m.m {
		ks = append(ks, k)
	}
	m.mu.Unlock()
	slices.Sort(ks)
	return ks
}
'''

# issue #2009: the host-map write journal, extracted from `_HOST_RUNTIME`
# above so it can be emitted only where it can be READ. Its one reader on
# this tier is `assert no_residue` inside a `lifecycle test` (the R4 host-map
# half below); a document without one can never consult the journal, so it
# gets none of it and emits byte-identically to before the fold -- which is
# what the self-host byte-agreement oracle (tests/test_selfhost_emit_go.py)
# pins. The five `@JOURNAL*@` slots below are the seams it cuts into the
# shared `Map` stub; `_host_runtime` fills all six together, so an emitted
# program either carries the whole journal or none of it.
_JOURNAL_RUNTIME = r'''// ---- host-map write journal (issue #2009) ------------------------------
//
// The R1 live-resource counter above proves every host object was RELEASED. It
// cannot see whether the release left the object's CONTENTS the way the bracket
// found them, and neither can the fiber count: an `undo` that deletes an entry
// some OTHER bracketed write put there returns both counters to zero and leaves
// the map silently short. This is the go mirror of the py reference tier's
// journal fold -- `_JOURNAL` / `_journal_note` / `_judge_journal` / `_not_reversed`
// and `NotReversed` in backends/python/runtime.py (7393-7530), armed by
// `Frame._journal_begin` (3620) and closed by `Frame._guard` (3690) -- so the
// same non-reversal is observable on this tier.
//
// The discipline, ported:
//
//   * the emitter arms the journal immediately before a bracket's forward write
//     (`Begin`, py `_journal_begin` -- emit.py:2066/2096/3103);
//   * a host-map WRITER notes FIRST, before it mutates (`journalNote`, py
//     `_journal_note` 7400), remembering what the key held;
//   * the journal is CLOSED where the bracket's inverse is REGISTERED
//     (`Guard`, py `_guard` 3690) and re-armed while that inverse RUNS, so a
//     key only the undo writes is judged too;
//   * the map judges its own journal as it is released (`journalJudge` as the
//     first statement of `Drop`, py `_judge_journal` 7428) and the activation
//     judges its frame's journal at unload (`Judge`, py `_judge_frame` 3638);
//   * a miss is a residue, and `assert no_residue` fails on it.

// revlJournalEntry is the FIRST bracketed write of one key: what the key held
// immediately before it, and which verb wrote it (py
// `store._journaled[key] = (prior, stack[0], verb)`, runtime.py:7400).
type revlJournalEntry struct {
	prior   any
	present bool
	verb    string
}

// revlFrameEntry is one key on the activation's own journal: the same three
// facts, plus how to read the key back at unload (py keeps the store itself in
// `frame._journal` and calls `store.data.get` at `_judge_frame`).
type revlFrameEntry struct {
	prior   any
	present bool
	verb    string
	read    func() (any, bool)
	// released reports whether the map this entry belongs to has already been
	// dropped -- py's `if store.closed: continue` in `_judge_frame`
	// (backends/python/runtime.py:3638): a released map is judged by its own
	// check, so the frame must not judge it twice.
	released func() bool
	// reported/mark read and write the map's shared `reported` set (py
	// `store._reported.add(key)` in `_not_reversed`, runtime.py:7412): a key
	// this frame already named is not named a second time when the map that
	// outlives the frame is finally released.
	reported func(string) bool
	mark     func(string)
}

// revlJournalKey identifies one (map, key) pair on an activation's journal --
// py's `(id(store), key)` (runtime.py:7400).
type revlJournalKey struct {
	store string
	key   string
}

// revlJournalFrame is the arming frame: the go counterpart of py's `Frame`
// journal state (runtime.py:3620-3645). One per activation, created by
// `revlJournalNew`; `open` is the stack depth it armed at, or -1 when closed.
type revlJournalFrame struct {
	open    int
	journal map[revlJournalKey]revlFrameEntry
}

// revlJournalStack is py's `_JOURNAL` -- the stack of frames with an open
// journal (runtime.py:7397), innermost last. revlJournalMisses is the judged
// non-reversals: the journal half of `assert no_residue`.
var (
	revlJournalMu     sync.Mutex
	revlJournalStack  []*revlJournalFrame
	revlJournalMisses []string
)

func revlJournalNew() *revlJournalFrame { return &revlJournalFrame{open: -1} }

// RevlJournalMisses returns the non-reversals judged so far.
func RevlJournalMisses() []string {
	revlJournalMu.Lock()
	defer revlJournalMu.Unlock()
	out := make([]string, len(revlJournalMisses))
	copy(out, revlJournalMisses)
	return out
}

// RevlJournalReset clears the journal between scenarios, beside HostReset.
func RevlJournalReset() {
	revlJournalMu.Lock()
	revlJournalStack = nil
	revlJournalMisses = nil
	revlJournalMu.Unlock()
}

// revlJournalRecord appends one non-reversal (py `_not_reversed`, 7412).
func revlJournalRecord(msg string) {
	revlJournalMu.Lock()
	revlJournalMisses = append(revlJournalMisses, msg)
	revlJournalMu.Unlock()
}

// revlJournalArmed is the innermost frame with an open journal, or nil -- py's
// `_JOURNAL.get()`, whose emptiness makes `_journal_note` a no-op (7400).
func revlJournalArmed() *revlJournalFrame {
	revlJournalMu.Lock()
	defer revlJournalMu.Unlock()
	if len(revlJournalStack) == 0 {
		return nil
	}
	return revlJournalStack[len(revlJournalStack)-1]
}

// Begin arms the journal on f (py `Frame._journal_begin`, 3620). A forward
// write that raised left the previous journal open, so a stale one is
// discarded first (py: `if self._open_journal is not None: self._take_journal()`).
func (f *revlJournalFrame) Begin() {
	revlJournalMu.Lock()
	defer revlJournalMu.Unlock()
	if f.open >= 0 && f.open <= len(revlJournalStack) {
		revlJournalStack = revlJournalStack[:f.open]
	}
	f.open = len(revlJournalStack)
	revlJournalStack = append(revlJournalStack, f)
}

// take closes f's journal and reports whether it was open (py
// `Frame._take_journal`, 3630). Truncating to the armed depth rather than
// popping recovers from a raise inside a nested frame.
func (f *revlJournalFrame) take() bool {
	revlJournalMu.Lock()
	defer revlJournalMu.Unlock()
	if f.open < 0 {
		return false
	}
	if f.open <= len(revlJournalStack) {
		revlJournalStack = revlJournalStack[:f.open]
	}
	f.open = -1
	return true
}

// Guard closes the journal and hands back an inverse that re-arms it while it
// runs (py `Frame._guard`, 3690): a key only the undo writes is judged too, and
// a raise out of the undo still disarms.
func (f *revlJournalFrame) Guard(inverse func() error) func() error {
	if !f.take() {
		return inverse
	}
	return func() error {
		revlJournalMu.Lock()
		f.open = len(revlJournalStack)
		revlJournalStack = append(revlJournalStack, f)
		revlJournalMu.Unlock()
		defer f.take()
		return inverse()
	}
}

// note records one key on f's own journal, first write wins (py
// `frame._journal.setdefault((id(store), key), ...)`, 7400).
func (f *revlJournalFrame) note(store string, k string, read func() (any, bool), released func() bool,
	reported func(string) bool, mark func(string), prior any, present bool, verb string) {
	revlJournalMu.Lock()
	defer revlJournalMu.Unlock()
	if f.journal == nil {
		f.journal = map[revlJournalKey]revlFrameEntry{}
	}
	key := revlJournalKey{store: store, key: k}
	if _, ok := f.journal[key]; !ok {
		f.journal[key] = revlFrameEntry{prior: prior, present: present, verb: verb,
			read: read, released: released, reported: reported, mark: mark}
	}
}

// Judge is py `Frame._judge_frame` (3638), run at unload.
func (f *revlJournalFrame) Judge() {
	revlJournalMu.Lock()
	journaled := f.journal
	f.journal = nil
	revlJournalMu.Unlock()
	for key, e := range journaled {
		if e.released() {
			continue // released: the map's own check judged it
		}
		if e.reported(key.key) {
			continue
		}
		now, nowPresent := e.read()
		if revlNotReversed("map", key.key, e.prior, e.present, e.verb, now, nowPresent, "when it unloaded") {
			e.mark(key.key)
		}
	}
}

// revlShown renders a journalled value for the message (py `_shown`, 7440).
func revlShown(v any, present bool) string {
	if !present {
		return "absent"
	}
	return fmt.Sprintf("%q", fmt.Sprintf("%v", v))
}

// revlSameValue is py `_same_value` (7445): presence is compared when either
// side is absent.
func revlSameValue(prior any, present bool, now any, nowPresent bool) bool {
	if !present || !nowPresent {
		return present == nowPresent
	}
	return fmt.Sprintf("%v", prior) == fmt.Sprintf("%v", now)
}

// revlNotReversed is py `_not_reversed` (7412): the key is back to what it held
// before the first bracketed write of it and no bracketed write put it there,
// so some `undo` destroyed it.
func revlNotReversed(tag string, k string, prior any, present bool, verb string, now any, nowPresent bool, when string) bool {
	if revlSameValue(prior, present, now, nowPresent) {
		return false
	}
	revlJournalRecord(fmt.Sprintf(
		"%s key %q held %s before the first bracketed `%s` of it and %s %s: an undo did not reverse its write",
		tag, k, revlShown(prior, present), verb, revlShown(now, nowPresent), when))
	return true
}

// wasReported / markReported are py `Map._reported` (runtime.py:7449), the
// shared set that keeps one key from being named twice -- once by the frame it
// outlived, once by its own release.
func (m *Map[V]) wasReported(k string) bool {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.reported[k]
}

func (m *Map[V]) markReported(k string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.reported == nil {
		m.reported = map[string]bool{}
	}
	m.reported[k] = true
}

// journalJudge is py `_judge_journal` (7428): the map's own journal, judged as
// the map is released.
func (m *Map[V]) journalJudge() {
	revlJournalMu.Lock()
	journaled := m.journaled
	m.journaled = nil
	revlJournalMu.Unlock()
	for k, e := range journaled {
		if m.wasReported(k) {
			continue
		}
		m.mu.Lock()
		raw, present := m.m[k]
		m.mu.Unlock()
		if revlNotReversed("map", k, e.prior, e.present, e.verb, raw, present, "when the map was released") {
			m.markReported(k)
		}
	}
}

// journalNote remembers what the key this write is about to touch held, on the
// innermost armed frame and on the map itself (py `_journal_note`, 7400).
// Called FIRST by every host-map writer, so the memory is of the pre-write
// state. A no-op when no frame has armed the journal.
func (m *Map[V]) journalNote(k string, verb string) {
	frame := revlJournalArmed()
	if frame == nil {
		return
	}
	m.mu.Lock()
	raw, present := m.m[k]
	m.mu.Unlock()
	frame.note(fmt.Sprintf("%p", m), k, func() (any, bool) {
		m.mu.Lock()
		defer m.mu.Unlock()
		v, ok := m.m[k]
		if !ok {
			return nil, false
		}
		return v, true
	}, func() bool {
		m.mu.Lock()
		defer m.mu.Unlock()
		return m.closed
	}, m.wasReported, m.markReported, raw, present, verb)
	revlJournalMu.Lock()
	if m.journaled == nil {
		m.journaled = map[string]revlJournalEntry{}
	}
	// FIRST write of the key wins: a later write of the same key would
	// otherwise overwrite the pre-bracket state with the state some other
	// write left, and the question this journal answers is what the map held
	// before the FIRST bracketed write of it (py's `if key not in
	// store._journaled`).
	if _, ok := m.journaled[k]; !ok {
		m.journaled[k] = revlJournalEntry{prior: raw, present: present, verb: verb}
	}
	revlJournalMu.Unlock()
}

'''

# (token, text when the journal is OFF, text when it is ON). Off is
# byte-for-byte the pre-#2009 `_HOST_RUNTIME`; the four pure insertions
# therefore have an empty off-text and `Drop` keeps its original one-liner.
_JOURNAL_SLOTS = (
    ("@JOURNAL@\n", "", _JOURNAL_RUNTIME),
    ("\t@JOURNAL_FIELDS@\n", "", "\t// journaled / reported are the map's own half of the write journal (issue\n\t// #2009) -- py's `Map._journaled` / `Map._reported`\n\t// (backends/python/runtime.py:7449). `journaled[key]` is the first\n\t// bracketed write of that key: what it held before, and which verb wrote\n\t// it. `Drop` judges it.\n\tjournaled map[string]revlJournalEntry\n\treported  map[string]bool\n\t// closed is py's `Map.closed` (backends/python/runtime.py:7449): set once\n\t// `Drop` has run. The frame's unload check skips a released map, because\n\t// the map's own check already judged it.\n\tclosed bool\n"),
    ("@JOURNAL_DROP@\n", 'func (m *Map[V]) Drop() { hostRecord("map.drop"); revlHostRelease() }\n', 'func (m *Map[V]) Drop() {\n\thostRecord("map.drop")\n\t// issue #2009: judge the journal BEFORE the entries go -- the point at\n\t// which py\'s `Map.drop` calls `_judge_journal(self)`\n\t// (backends/python/runtime.py:7473), the last moment the map can still\n\t// say what it holds.\n\tm.journalJudge()\n\tm.mu.Lock()\n\tm.closed = true\n\tm.mu.Unlock()\n\trevlHostRelease()\n}\n'),
    ("\t@JOURNAL_INSERT@\n", "", '\tm.journalNote(k, "insert")\n'),
    ("\t@JOURNAL_INSERT_IF_ABSENT@\n", "", '\t// the note is taken BEFORE the membership test, as py\'s\n\t// `insert_if_absent` does (backends/python/runtime.py:7506)\n\tm.journalNote(k, "insert_if_absent")\n'),
    ("\t@JOURNAL_REMOVE@\n", "", '\tm.journalNote(k, "remove")\n'),
)

# Set from the document at the entry of each path that emits a host runtime
# (`_emit` and `_emit_v3_combined`, both of which call `_host_runtime`): True
# only when this document holds a `lifecycle test` with an `assert
# no_residue`, i.e. only when something can read the journal at all.
_JOURNAL_MODE = False


def _journal_readable(ir: dict) -> bool:
    """issue #2009: can this document READ the host-map write journal?

    Its one reader on this tier is the R4 host-map half of `assert
    no_residue`, and `assert no_residue` only exists inside a `lifecycle
    test` (src/revl/lower.py:6150). Without one, nothing can ever consult
    the journal, so a document that has no such reader emits byte-identically
    to before the fold -- which is what the self-host byte-agreement oracle
    (tests/test_selfhost_emit_go.py) pins."""
    return any(
        step.get("step") == "assert_no_residue"
        for test in (ir.get("tests") or []) if test.get("lifecycle")
        for step in (test.get("body") or [])
    )


# ==========================================================================
# ir_version 3 — the pure / typed-core tier (docs/syntax-2.0.md).
#
# v3 is PURE: no stc-go runtime. It lowers to ordinary Go, so `go build`
# + `go test` IS the execution gate. Structure mirrors backends/rust/emit.py
# (the closest compiled/typed analog) in Go idioms:
#
#   * records            -> Go structs (fields keep their revl names, unexported)
#   * user ADTs/enums    -> a sealed-interface + case-struct tagging, and
#                           `match` -> a Go type switch (mirrors the JAVA tier's
#                           sealed variants; Go has no native sum type)
#   * built-in Opt      -> a two-value struct RevlOpt[T]{Value; Ok} (item 434
#                          (d): no heap box for an escaping Opt); match on `.Ok`
#   * built-in Result   -> a generic sealed interface RevlResult[T,E]
#   * stdlib builtins    -> typed helpers, generics for the List overloads
#   * `test` blocks      -> func TestXxx(t *testing.T) asserting computed values
#
# Reserved-name safety, fn-type parsing and generic-arg splitting are local to
# this section so the v1/v2 path (which must stay byte-identical) is untouched.
# ==========================================================================

_GO_RESERVED = {
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "for", "func", "go", "goto", "if", "import", "interface",
    "map", "package", "range", "return", "select", "struct", "switch", "type",
    "var", "nil", "true", "false", "iota",
    # The TYPE names the prelude declares at package scope (`RevlResult`/
    # `RevlOpt` the ADTs, the lifecycle `RevlFrame`/`RevlTimer`/
    # `RevlTeardownRecord`, the stream/event `Stream`/`Subscription`/
    # `EventContract`, and the `RevlOk`/`RevlErr`/`RevlOpt` constructors). A
    # user `type RevlResult` used to emit a SECOND package-scope declaration of
    # the runtime type, so the package did not build; escaping it off the name
    # is the same #553 cluster-C posture as the predeclared set below.
    "RevlResult", "RevlOk", "RevlErr", "RevlOpt", "RevlFrame", "RevlTimer",
    "RevlTeardownRecord", "Stream", "Subscription", "EventContract",
    # `RevlSpawnHandle` is the spawn runtime's handle struct, declared at
    # package scope by the live (stc-go) path. It was the one injected type
    # name this set missed, so `type RevlSpawnHandle = { .. }` emitted a second
    # package-scope declaration and the package did not build (#553 cluster-C,
    # type-name half). Note this only bites programs that keep the live path
    # (a `lifecycle test` or a stream); a pure typed-core program drops
    # components and never emits the handle at all.
    "RevlSpawnHandle",
    # Go's PREDECLARED identifiers (builtins and primitive type names) are not
    # keywords, but they live in the universe block, so a package-level
    # `func`/`type` decl OR a local/param of the same name shadows them for the
    # rest of that scope. The names below are the ones the emitter references by
    # BARE name in the code it emits into the user's package — the builtins
    # `len`/`make`/`append`/`copy`/`delete`/`panic`, the primitive types
    # `int`/`int32`/`int64`/`string`/`bool`/`byte`/`rune`/`float64`/`uint32`,
    # `error`, and the generic constraints `any`/`comparable`. A user `fn len`,
    # `type error`, or `fn reassigned(parts, len: Int)` used to shadow one and
    # break `go build` (a runtime helper's `len(s)` binding the user's
    # `func len(int64) int64`). This is the #553 cluster-C method-hijack class,
    # loud here where py's identical collision was a SILENT wrong value; the
    # portability floor needs both tiers to accept the program the checker does.
    # The emitter controls its own reference sites (literal text, never through
    # `_v3_ident`), so escaping the colliding USER name through the injective
    # ladder below closes it — the user's `len` emits as `len_`, the emitter's
    # `len(...)` stays the builtin.
    #
    # Issue #3161: the WHOLE predeclared set is reserved, not only the subset
    # this emitter was known to spell. The subset was measured against the code
    # emitted at the time, but the emitter also writes `recover()` (the
    # lifecycle test driver and the component `Apply` guard), `close`, `cap`,
    # `clear` and `uint64`, and a later helper can add another. A zero-argument
    # `fn recover` compiles and the deferred `if r := recover(); r != nil`
    # guard calls the USER fn, so a real panic is no longer recovered and an
    # ordinary lifecycle test fails at the end of every run. Reserving the whole
    # universe-block set means a helper added later cannot reopen the hole, and
    # over-reserving only renames a user binding of that spelling (an injective
    # ladder shift, never a wrong value). `selfhost/emit_go.rvl::is_go_reserved`
    # carries the identical set, so the byte-agreement oracle stays exact; the
    # `clear` parameter of `emit_go_corpus/accumulators.rvl` now emits `clear_`
    # in both implementations. Go service methods are emitted capitalized
    # (`r.Close()`), so they never reach `_v3_ident`'s predeclared check and
    # need no exclusion. None of these end in `_`, so the ladder stays injective
    # and a mangled name never re-enters the set.
    "any", "append", "bool", "byte", "cap", "clear", "close", "comparable",
    "complex", "complex64", "complex128", "copy", "delete", "error", "float32",
    "float64", "imag", "int", "int8", "int16", "int32", "int64", "len", "make",
    "max", "min", "new", "panic", "print", "println", "real", "recover", "rune",
    "string", "uint", "uint8", "uint16", "uint32", "uint64", "uintptr",
}

_V3_PRIM = {
    "Int": "int64",
    "Int32": "int32",
    "Str": "string",
    "Bool": "bool",
    "Float": "float64",
    "Bytes": "[]byte",
}


def _v3_ident(name, role: str) -> str:
    """The pure-v3 counterpart of `_safe_local`, over the full Go keyword set.

    Same injective rule (see `_safe_local`): escape a name iff the name OR any
    name reachable from it by dropping trailing `_` is a Go keyword, an
    `_EMITTER_RESERVED` helper name or a name in the helper namespace
    (`_REVL_HELPER_PREFIX_RE`, issue #3168), by exactly one `_`. The plain
    "reserved -> name + '_'" map sent both `func` and the equally legal revl
    identifier `func_` to `func_`, so two distinct revl locals became one Go
    local and `go build` reported "no new variables on left side of :=": a
    loud break here, a SILENT capture on the python tier from the same shape.
    A `revl*` user binding is escaped for the same reason a keyword is: the
    emitter's bare helper call inside the function must keep binding the
    helper (issue #3168)."""
    if not isinstance(name, str) or not name:
        raise EmitError(f"invalid {role} identifier: {name!r}")
    root = name
    while root:
        if (root in _GO_RESERVED or _REVL_HELPER_PREFIX_RE.match(root) is not None):
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


_RAW_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def _raw_go_ident(name, role: str) -> str:
    """Validate a user identifier and return it VERBATIM (no mangling). Used for
    an event's idempotency key (item 130 Slice 5): the key is emitted as a STRING
    literal that the runtime uses to index the delivered item's raw JSON field,
    so it must stay its source spelling — mangling would break the lookup.
    Mirrors the ts emitter's `_raw_ident`."""
    if not isinstance(name, str) or not _RAW_IDENT_RE.match(name):
        raise EmitError(f"invalid {role} identifier: {name!r}")
    return name


def _v3_split_generic(inner: str) -> list[str]:
    """Split `A, B` at top-level commas (depth-aware for nested generics)."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
    parts.append(inner[start:].strip())
    return parts


# A user generic variant (`type Mb[T] = Jj(T) | Nn`, issue #2471) lowers to Go
# generics: `type Mb[T any] interface { isMb(T) }` with one `MbJj[T any]` struct
# per case. Every use site names the instantiation (`Mb[int64]`, `MbJj[int64]`),
# because Go cannot infer a type argument from a composite literal or from the
# position a value flows into. The helpers below work on surface spellings.

_V3_TYPE_WORD = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


def _v3_generic_variant(surface, types):
    """`(head, params, args)` for an applied generic user variant (`Mb[Int]`),
    else None. A bare head of a generic variant answers its params as `any`."""
    if not (isinstance(surface, str) and isinstance(types, dict)):
        return None
    s = surface.strip()
    head, args = s, None
    if "[" in s and s.endswith("]"):
        head, args = s[: s.index("[")], _v3_split_generic(s[s.index("[") + 1: -1])
    spec = types.get(head)
    if not (spec and spec.get("kind") == "variant" and spec.get("params")):
        return None
    params = list(spec["params"])
    if args is None or len(args) != len(params):
        args = ["any"] * len(params)
    return head, params, args


def _v3_subst(surface, mapping: dict):
    """`surface` with each whole-word type parameter replaced from `mapping`."""
    if not (isinstance(surface, str) and mapping):
        return surface
    return _V3_TYPE_WORD.sub(lambda m: mapping.get(m.group(0), m.group(0)), surface)


def _v3_unify(pattern, actual, params, bound: dict) -> None:
    """Bind the type parameters `pattern` mentions from the matching parts of
    `actual` (`List[T]` against `List[Int]` binds `T` to `Int`)."""
    if not (isinstance(pattern, str) and isinstance(actual, str)):
        return
    p, a = pattern.strip(), actual.strip()
    if p in params:
        if a != "any" and not bound.get(p):
            bound[p] = a
        return
    if "[" in p and p.endswith("]") and "[" in a and a.endswith("]") \
            and p[: p.index("[")] == a[: a.index("[")]:
        ps = _v3_split_generic(p[p.index("[") + 1: -1])
        as_ = _v3_split_generic(a[a.index("[") + 1: -1])
        if len(ps) == len(as_):
            for pi, ai in zip(ps, as_):
                _v3_unify(pi, ai, params, bound)



def _v3_fn_type_params(fn: dict, types: dict) -> list[str]:
    """The type parameters of a function signature, in first-use order.

    The IR carries the author's spelling (`fn id[T](x: T) -> T` arrives as
    params typed `T`, with no parameter list), so the emitter applies the
    checker's implicit rule (`is_tparam_name`): a single-uppercase name that
    no `type` declares is a type parameter. issue #2495

    An explicit list (`fn first[Elem](xs: List[Elem]) -> Elem`) rides the IR
    as `type_params` and is used instead, in declaration order: with one the
    checker turns the heuristic off, so `Elem` is a type parameter and a stray
    `E` is not. A listed name no parameter or return mentions is dropped, as
    nothing at a call could bind it. issue #2545"""
    found: list[str] = []
    declared = types if isinstance(types, dict) else {}
    surfaces = [p.get("type") for p in fn.get("params") or []] + [fn.get("returns")]
    explicit = fn.get("type_params")
    if isinstance(explicit, list) and explicit:
        used = {w for s in surfaces if isinstance(s, str)
                for w in _V3_TYPE_WORD.findall(s)}
        return [t for t in explicit if isinstance(t, str) and t in used]
    for surface in surfaces:
        if not isinstance(surface, str):
            continue
        for word in _V3_TYPE_WORD.findall(surface):
            if (len(word) == 1 and word.isupper() and word not in declared
                    and word not in found):
                found.append(word)
    return found


def _v3_has_unbound_arg(surface, types: dict) -> bool:
    """Does the surface type carry an unbound (`any`) type argument of a
    generic variant at any depth? `Mb[Mb[any]]` does (issue #2497), `Mb[any]`
    does, `List[Mb[Int]]` does not."""
    if not isinstance(surface, str):
        return False
    s = surface.strip()
    generic = _v3_generic_variant(s, types)
    if generic is not None and "any" in generic[2]:
        return True
    if "[" in s and s.endswith("]"):
        return any(_v3_has_unbound_arg(a, types)
                   for a in _v3_split_generic(s[s.index("[") + 1: -1]))
    return False


def _v3_list_elem(item_types: list, types: dict):
    """The element type of an unpinned list literal: the first item type with
    no unbound generic variant argument at any depth (`[Nn, Jj(4)]` is a
    `List[Mb[Int]]`, issue #2471; `[Jj(Nn), Jj(Jj(1)), Nn]` is a
    `List[Mb[Mb[Int]]]`, issue #2497), else the first item type known at all."""
    known = [t for t in item_types if t]
    for t in known:
        if not _v3_has_unbound_arg(t, types):
            return t
    return known[0] if known else None


def _v3_refuse_unbound(instance, case: str, types: dict) -> None:
    """Refuse a generic variant construction whose type argument nothing pins.
    Go infers no type argument from where a value flows later, and `any` is a
    different instantiation (`Mb[any]` is not `Mb[int64]`), so the package
    would not build (issue #2471)."""
    generic = _v3_generic_variant(instance, types)
    if generic is None or "any" not in generic[2]:
        return
    head, params, args = generic
    free = ", ".join(p for p, a in zip(params, args) if a == "any")
    raise EmitError(
        f"variant case `{case}`: type '{head}[{', '.join(params)}]' has no "
        f"type argument for {free} at this construction - neither its flow "
        "target nor its payload pins it, and Go infers no type argument from "
        "later use; annotate the value or pass it where a typed parameter "
        "pins it")

def _erase_async(ret: str) -> str:
    """Erase the async color from a function-type return (roadmap item 92/94).

    `Async[T]` colors a first-class callback on the py/ts tiers (async/await);
    the go tier has no async-fn machinery, so an `Async[T]` return erases to its
    concrete `T` — `(Str) -> Async[Str]` renders `func(string) string`, not the
    invalid `func(string) Async[Str]` that leaked before. `Async` is
    position-restricted to a fn-type return (typecheck.py), so this is the only
    site it can reach the emitter.
    """
    r = ret.strip()
    if r.startswith("Async[") and r.endswith("]"):
        return r[len("Async["):-1].strip()
    return ret


def _v3_split_fn_type(name: str):
    """`(A, B) -> C` -> (["A","B"], "C") or None when not a function type."""
    if "->" not in name:
        return None
    depth = 0
    for i in range(len(name) - 1):
        ch = name[i]
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        elif ch == "-" and name[i + 1] == ">" and depth == 0:
            params_src = name[:i].strip()
            returns = name[i + 2:].strip()
            if not (params_src.startswith("(") and params_src.endswith(")")):
                return None
            inner = params_src[1:-1].strip()
            params = [p for p in _v3_split_generic(inner)] if inner else []
            return params, returns
    return None


def _v3_host_constructor(callee: dict, ctx) -> str | None:
    """`Pool.open(..)` in a plain top-level `fn` -> the Go name `PoolOpen`.

    issue #1356. The frontend lowers a host verb to a `host` IR node only in a
    component position; in a pure `fn` body it stays a `call` on a `field` of
    a `var` named for the family root, and this renderer printed the source
    spelling `Pool.Open(..)`. Go's host runtime declares the constructors as
    FREE functions (`func PoolOpen(url string, size int64) *Pool`) and only
    the per-instance verbs as methods, so the family root has no `Open`.

    Answers None for anything that is not one of those roots, including a
    local binding or a declared type that happens to share the name: a
    receiver the document bound is an ordinary value with ordinary methods.
    """
    if callee.get("kind") != "field":
        return None
    target = callee.get("target") or {}
    if target.get("kind") not in ("var", "name"):
        return None
    root = target.get("name") or target.get("id")
    if root not in _V3_HOST_ROOTS:
        return None
    if root in ctx.var_types or root in (ctx.types or {}):
        return None
    verb = callee.get("name")
    go = _camel(root) + _camel(verb)
    # Keyed on the DOTTED host verb, the spelling `_expr`'s own host arm uses,
    # rather than on the bare method name: the two paths lower the same verb
    # and a second spelling of the same test would read as a second construct.
    if f"{root}.{verb}" == "Map.new":
        # item 113: the host Map is generic and Go cannot infer `V` from the
        # argument-less constructor. A pure-fn `Map.new()` has no enclosing
        # let-effect to learn the value type from, so it takes the historical
        # surface, exactly as `_expr`'s fallback does.
        return f"{go}[string]"
    return go


def _go_v3_type(t, types: dict) -> str:
    """Surface type -> Go type for the v3 tier."""
    if t is None or t == "" or t == "Unit":
        return ""
    t = str(t).strip()
    if t in _V3_PRIM:
        return _V3_PRIM[t]
    if t == "Any" or t == "any":
        # revl's `Any` wildcard — a value whose static type only the runtime
        # knows (docs/stdlib-json.md) — erases to Go's `any` (interface{}),
        # the mirror of rust's `cordis::Value`. A JSON document decoded with
        # `encoding/json` into an `any` is exactly this shape. The lowercase
        # `"any"` spelling is the emitter's own placeholder for an unpinned
        # Opt/Result type parameter (`Ok(1)` with no expected type pins the
        # err side to `any`); it is the Go type `any`, so it must round-trip
        # to `any` here and NOT fall through to `_v3_ident`, which — since
        # #680 added `any` to `_GO_RESERVED` to escape a USER identifier named
        # `any` — would mangle it to the undefined `any_`.
        return "any"
    if t == "Value":
        # issue #1923: as in `_go_type` above, `Value` is a reserved builtin with
        # no declaration to point at, so a record field of that type rendered the
        # surface spelling (`Value Value`) and `go build` answered
        # `undefined: Value`. Erase the erased-dynamic type to Go's `any`.
        return "any"
    fn = _v3_split_fn_type(t)
    if fn is not None:
        params, returns = fn
        rendered = ", ".join(_go_v3_type(p, types) for p in params)
        ret = _go_v3_type(_erase_async(returns), types)
        return f"func({rendered}) {ret}".rstrip()
    if "[" in t and t.endswith("]"):
        head = t[: t.index("[")]
        inner = t[t.index("[") + 1: -1]
        if head == "List":
            return "[]" + _go_v3_type(inner, types)
        if head == "Opt":
            return f"RevlOpt[{_go_v3_type(inner, types)}]"
        if head == "Result":
            ok, err = _v3_split_generic(inner)
            return f"RevlResult[{_go_v3_type(ok, types)}, {_go_v3_type(err, types)}]"
        if head == "Map":
            k, v = _v3_split_generic(inner)
            return f"map[{_go_v3_type(k, types)}]{_go_v3_type(v, types)}"
    generic = _v3_generic_variant(t, types)
    if generic is not None:
        # issue #2471: `Mb[Int]` is the Go instantiation `Mb[int64]`
        head, _params, args = generic
        rendered = ", ".join(_go_v3_type(a, types) or "struct{}" for a in args)
        return f"{_v3_ident(head, 'type name')}[{rendered}]"
    if isinstance(types, dict) and t in types:
        return _v3_ident(t, "type name")
    # Unknown named type: pass through as an identifier.
    return _v3_ident(t, "type name")


def _go_v3_reserved_idents(node) -> set[str]:
    """All user identifiers that can occupy a generated Go scope."""
    reserved: set[str] = set()
    for item in _v3_walk_nodes(node):
        for key in ("name", "bind"):
            value = item.get(key)
            if isinstance(value, str) and value:
                reserved.add(_v3_ident(value, "binding"))
    return reserved


def _go_v3_fresh_ident(base: str, reserved: set[str]) -> str:
    candidate = base
    suffix = 0
    while candidate in reserved:
        candidate = f"{base}{suffix}"
        suffix += 1
    return candidate


class _V3GoCtx:
    """Names and layouts visible to the v3 Go expression/statement emitters."""

    def __init__(
        self, types: dict, functions: list, externs: list, tests: list | None = None,
    ) -> None:
        self.types = types or {}
        self.var_types: dict[str, str | None] = {}
        self.function_ret: dict[str, str | None] = {
            fn.get("name"): fn.get("returns") for fn in functions or []
        }
        self.extern_ret: dict[str, str | None] = {
            ex.get("name"): ex.get("returns") for ex in externs or []
        }
        # Declared parameter surface types, keyed by fn/extern name — the flow
        # target for a call argument. Threading these lets a bare `None`, an
        # untyped empty list, or a `Some(literal)` in argument position pick up
        # the concrete element type the callee's signature pins (item 280);
        # without it they erased to `None`/`[]any`/`RevlSome[any]` at the call.
        self.function_params: dict[str, list] = {
            fn.get("name"): [p.get("type") for p in fn.get("params") or []]
            for fn in functions or []
        }
        self.extern_params: dict[str, list] = {
            ex.get("name"): [p.get("type") for p in ex.get("params") or []]
            for ex in externs or []
        }
        # issue #2495: the type parameters of each generic function, so a call
        # can bind them from its arguments (`_go_v3_generic_call`).
        self.function_tparams: dict[str, list] = {
            fn.get("name"): _v3_fn_type_params(fn, types or {})
            for fn in functions or []
        }
        # `{name: builder}` for the Str accumulators of the loops currently
        # being rendered, and a per-function counter that keeps two sequential
        # loops from declaring the same builder twice in one Go scope;
        # see `_v3_str_accumulators` (item 434 (e)).
        self.str_builders: dict = {}
        self.str_builder_seq = 0
        self.reserved_idents: set[str] = set()
        module_idents = _go_v3_reserved_idents([
            types, functions, externs, tests or [],
        ])
        module_idents.update(
            _v3_ident(name, "type name") for name in (types or {})
        )
        self.strings_alias = (
            _go_v3_fresh_ident("_revlStrings", module_idents)
            if "strings" in module_idents else "strings"
        )
        # `{id(while node): (str name, index name)}` for the code-point scan
        # loops of the current function, `{(str, index): rune var}` for the one
        # being rendered, and the counter that keeps two sibling scans from
        # declaring the same rune variable twice in one Go scope;
        # see `_v3_scan_loops` (item 434 (c) stage two).
        self.scan_loops: dict = {}
        self.scan_cursors: dict = {}
        self.scan_seq = 0
        self.case_adt: dict[str, str | None] = {}
        self.case_payload: dict[str, str | None] = {}
        self.record_by_fields: dict[tuple, str | None] = {}
        # every declared record per field-set, for a literal the field-set
        # alone does not name (see `resolve_record`)
        self.records_with_fields: dict[tuple, list[str]] = {}
        self.ret_type: str | None = None
        # `{binding: declared type}` the current body hands each local on to;
        # see `_v3_flow_hints`.
        self.flow_hints: _FlowHints = _FlowHints()
        # feature flags set during rendering / used at module assembly
        self.needs_fmt = False
        self.used_stdlib = False
        self.needs_reflect = False      # structural `==` on a non-scalar
        self.needs_float_div = False    # `/` (true division, IEEE at zero)
        self.needs_float_rem = False    # `%` on Float (math.Mod)
        self.needs_float_lit = False    # a Float literal, through revlF
        self.needs_ftoa = False         # canonical Float -> Str in interpolation
        self.needs_int_arith = False    # div_floor / div_euclid / mod
        self.needs_overflow = False     # trapping + - * on Int
        self.needs_overflow32 = False   # trapping + - * on Int32, and to_int32
        self.needs_parse_int = False    # Str.to_int (revlParseInt helper)
        # `v[k]` on an `Any`-typed receiver (issue #1356): go's index operator
        # is type-directed, so the read goes through `revlAnyIndex`.
        self.needs_any_index = False
        # Int -> Str through strconv.FormatInt rather than fmt.Sprintf("%d"):
        # `%d` takes ...any and boxes the operand (item 434 (f)).
        self.needs_strconv = False
        # a strings.Builder for a loop accumulator (item 434 (e)); needs
        # `strings` WITHOUT the rest of the stdlib preamble `used_stdlib` pulls
        self.needs_strings = False
        # Packages an extern @go body asked to be hoisted into the module's
        # import block via a `//revl:import [alias] <path>` directive (see
        # _emit_v3_go_externs). A verbatim extern body cannot carry its own
        # `import`, so the directive is the principled seam.
        self.extern_imports: set[str] = set()
        # spec -> where it was first asked for (`extern `x`: '//revl:import
        # ...'`), so an alias clash in the import block names the directive
        self.extern_import_sources: dict[str, str] = {}
        for name, spec in self.types.items():
            if spec.get("kind") == "record":
                key = tuple(sorted((spec.get("fields") or {}).keys()))
                self.record_by_fields[key] = (
                    name if key not in self.record_by_fields else None
                )
                self.records_with_fields.setdefault(key, []).append(name)
            elif spec.get("kind") == "variant":
                for case in spec.get("cases") or []:
                    cname = case.get("name")
                    self.case_payload[cname] = case.get("payload")
                    self.case_adt[cname] = (
                        None if cname in self.case_adt else name
                    )

    def find_record(self, fields: list, expected=None) -> str | None:
        """`resolve_record`, or None where it would refuse."""
        try:
            return self.resolve_record(fields, expected)
        except EmitError:
            return None

    def resolve_record(self, fields: list, expected=None) -> str:
        """The RAW name of the record a literal with these fields builds.

        A field-set one record owns names it. When several records share the
        field-set it is the declared target type the literal flows into (a
        `return`, an assignment, an argument, a field of a known record), and
        only a target whose field-set matches exactly counts; with none the
        literal is refused rather than guessed."""
        key = tuple(sorted(fields))
        candidates = self.records_with_fields.get(key, [])
        if isinstance(expected, str) and expected in candidates:
            return expected
        name = self.record_by_fields.get(key)
        if name is None:
            if len(candidates) > 1:
                raise EmitError(
                    "cannot infer Go struct type for record literal with "
                    f"fields {sorted(fields)!r}: {', '.join(candidates)} share "
                    "them and no declared target type picks one"
                )
            raise EmitError(
                "cannot infer Go struct type for record literal with fields "
                f"{sorted(fields)!r} — no unique record has exactly those fields"
            )
        return name

    def record_type_for_fields(self, fields: list, expected=None) -> str:
        return _v3_ident(self.resolve_record(fields, expected), "type name")


# The total, value-returning forms (docs/arithmetic.md): same value as the
# faulting operations where it fits, Err(reason) instead of the fault
# otherwise. `checked_add/sub/mul` answer the overflow; the division forms
# answer a zero divisor too.
_GO_CHECKED_ARITH = ("checked_add", "checked_sub", "checked_mul")
_GO_CHECKED_DIV = ("checked_div_trunc", "checked_div_floor",
                   "checked_div_euclid", "checked_mod")
_GO_CHECKED_FORMS = _GO_CHECKED_ARITH + _GO_CHECKED_DIV
_GO_DIV_ZERO_MSG = "revl: division by zero"
_GO_INT_OVERFLOW_MSG = "revl: Int overflow"


# Single-character ASCII classification (item 233, docs/stdlib-2.0.md
# §Str.is_alnum), the same contract the python tier lowers inline: `0`-`9`,
# `a`-`z`/`A`-`Z`, their union, and space/tab/LF/CR. Go compares strings
# bytewise, and byte order IS code-point order for ASCII, so the chained
# comparison matches python's. It stays total as python's does: an empty
# receiver compares less than "0", so it is false rather than a fault, and
# multi-character input (outside the per-character contract) never panics.
# An immediately-applied func literal evaluates the receiver exactly once.
_GO_CHAR_CLASS = {
    "is_digit": '"0" <= _rc && _rc <= "9"',
    "is_alpha": '("a" <= _rc && _rc <= "z") || ("A" <= _rc && _rc <= "Z")',
    "is_alnum": ('("0" <= _rc && _rc <= "9") || ("a" <= _rc && _rc <= "z") '
                 '|| ("A" <= _rc && _rc <= "Z")'),
    "is_space": '_rc == " " || _rc == "\\t" || _rc == "\\n" || _rc == "\\r"',
}


def _go_char_class(method: str, target: str) -> str:
    return f"func(_rc string) bool {{ return {_GO_CHAR_CLASS[method]} }}({target})"


# Int.to_char (issue #2285, docs/stdlib-2.0.md §Int.to_char) as a closure
# applied to the receiver, so the receiver is evaluated once and no helper has
# to be gated on use.
_GO_TO_CHAR = ('func(n int64) string { if n < 0 || n > 0x10FFFF || '
               '(n >= 0xD800 && n <= 0xDFFF) { return "" }; '
               'return string(rune(n)) }')


def _v3_builtin_ret_type(method, recv_type):
    if method in ("length", "indexOf", "charCodeAt", "codepoint_at",
                  "div_trunc", "div_floor", "div_euclid", "mod"):
        return "Int"
    # `to_int` is BOTH the Int32 widen and the Str parse (FR-9): the result
    # type follows the receiver, exactly as the checker dispatches it.
    if method == "to_int":
        return "Opt[Int]" if recv_type == "Str" else "Int"
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str), and its
    # one-code-point sibling (issue #2285, §Int.to_char).
    if method in ("to_str", "to_char"):
        return "Str"
    if method == "to_int32":
        return "Int32"
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith).
    if method in ("startsWith", "endsWith") or method in _GO_CHAR_CLASS:
        return "Bool"
    # The total forms (docs/arithmetic.md) produce a Result value.
    if method in _GO_CHECKED_FORMS:
        return "Result[Int, Str]"
    if method in ("charAt", "repeat", "join"):
        return "Str"
    if method == "split":
        return "List[Str]"
    if method in ("slice", "concat", "push"):
        return recv_type
    # The Map value type (docs/stdlib-2.0.md §Map).
    if method == "set":
        return recv_type
    if method == "remove":
        return recv_type
    if method == "size":
        return "Int"
    if method == "keys":
        return "List[Str]"
    if method == "has":
        return "Bool"
    if method == "lookup":
        if isinstance(recv_type, str) and recv_type.startswith("Map[") and recv_type.endswith("]"):
            _, v = _v3_split_generic(recv_type[4:-1])
            return f"Opt[{v}]"
        return None
    return None


def _go_v3_infer_type(node, ctx: _V3GoCtx):
    """Surface type of an expression when knowable, else None."""
    if not isinstance(node, dict):
        return None
    # a marked Int -> Float coercion site yields a Float (docs/arithmetic.md):
    # without this, `let x: Float = 3` declared `var x int64 = float64(3)`.
    if node.get("widen") == "Float":
        return "Float"
    if node.get("widen") == "Int":
        return "Int"  # Int32 widened to Int
    kind = node.get("kind")
    if kind in ("decode", "encode") and "type" in node:
        # issue #3611: `decode T from v` is a Result, `encode v` an Any
        if kind == "encode":
            return "Any"
        from revl.codec_plan import decode_error_type
        return f"Result[{node['type']}, {decode_error_type(ctx.types) or 'DecodeError'}]"
    if kind == "lit":
        v = node.get("value")
        if isinstance(v, bool):
            return "Bool"
        if isinstance(v, int):
            return "Int"
        if isinstance(v, float):
            return "Float"
        if isinstance(v, str):
            return "Str"
        return None
    if kind in ("var", "name"):
        return ctx.var_types.get(node.get("name") or node.get("id"))
    if kind == "interp":
        return "Str"
    if kind == "field":
        tt = _go_v3_infer_type(node.get("target"), ctx)
        spec = ctx.types.get(tt) if isinstance(tt, str) else None
        if spec and spec.get("kind") == "record":
            return (spec.get("fields") or {}).get(node.get("name"))
        return None
    if kind == "record_update":
        # a copy of the base keeps its type
        return _go_v3_infer_type(node.get("base"), ctx)
    if kind == "index":
        # a Map subscript answers the map's declared VALUE type (#957); without
        # it the binding is untyped and a later `.length()`/`.slice()` on it
        # picks the LIST helper and does not build
        if node.get("value_type"):
            return node["value_type"]
        tt = _go_v3_infer_type(node.get("target"), ctx)
        if isinstance(tt, str) and tt.startswith("List[") and tt.endswith("]"):
            return tt[5:-1]
        return None
    if kind == "len":
        # `xs.length` in a pure fn body: Int, whatever the sized receiver.
        return "Int"
    if kind == "builtin":
        return _v3_builtin_ret_type(
            node.get("method"), _go_v3_infer_type(node.get("target"), ctx)
        )
    if kind == "maplit":
        # `Map.empty()` — the empty literal carries its pin when the author's
        # annotation supplied one (roadmap 76b); otherwise it stays unknown.
        return node.get("expected")
    if kind == "list":
        exp = node.get("expected")
        if isinstance(exp, str) and exp.startswith("List[") and exp.endswith("]"):
            return exp
        items = node.get("items") or []
        el = _v3_list_elem([_go_v3_infer_type(it, ctx) for it in items],
                           ctx.types)
        return f"List[{el}]" if el else None
    if kind == "call":
        callee = node.get("callee") or {}
        if callee.get("kind") == "var":
            nm = callee.get("name")
            if nm in ("Some", "None", "Ok", "Err"):
                return _go_v3_infer_ctor(nm, node.get("args") or [], ctx)
            generic = _go_v3_generic_call(nm, node.get("args") or [], ctx,
                                          node.get("expected"))
            if generic is not None:
                # issue #2495: `id(p)` answers the instantiation, not `T`
                return _v3_subst(ctx.function_ret.get(nm), generic[1])
            return (ctx.function_ret.get(nm) or ctx.extern_ret.get(nm)
                    or _v3_fn_value_ret(ctx.var_types.get(nm)))
        return None
    if kind == "bin":
        op = node.get("op")
        if op in ("==", "===", "!=", "!==", "<", ">", "<=", ">=", "&&", "||"):
            return "Bool"
        if node.get("operands") == "Int32" and op in ("+", "-", "*"):
            return "Int32"  # Int32 arithmetic stays Int32 (docs/arithmetic.md)
        if op in ("&", "|", "^", "<<", ">>"):
            return "Int32"  # bitwise ops are Int32-only (docs/arithmetic.md)
        if node.get("operands") == "Float" and op in ("+", "-", "*"):
            return "Float"
        if op == "+":
            lt = _go_v3_infer_type(node.get("left"), ctx)
            rt = _go_v3_infer_type(node.get("right"), ctx)
            if lt == "Str" or rt == "Str":
                return "Str"
            return lt or rt
        if op == "/":
            return "Float"  # true division (docs/arithmetic.md)
        if op in ("-", "*", "%"):
            # The node carries the operand type the checker resolved, and
            # `Float` arithmetic answers a Float. Before item 434 (f) this
            # returned a flat "Int", which no caller could tell from a real
            # one: interpolation then rendered `(0.0 - 1.0) * 0.0` through
            # `%v` instead of the canonical revlFtoa
            # (tests/test_cross_tier_execution.py's negative-zero probe).
            if node.get("operands") == "Float":
                return "Float"
            return "Int"
        return None
    if kind == "un":
        if node.get("op") == "!":
            return "Bool"
        if node.get("op") == "~":
            return "Int32"  # bitwise complement is Int32-only (docs/arithmetic.md)
        return _go_v3_infer_type(node.get("operand"), ctx)
    if kind == "if":
        return (_go_v3_infer_type(node.get("then"), ctx)
                or _go_v3_infer_type(node.get("else"), ctx))
    if kind == "record":
        try:
            return ctx.record_type_for_fields([f[0] for f in node.get("fields") or []])
        except EmitError:
            return None
    if kind == "adt":
        case = node.get("case")
        if case in ("Some", "None", "Ok", "Err"):
            return _go_v3_infer_ctor(case, node.get("args") or [], ctx)
        return (_go_v3_applied_variant(ctx, case, None, node.get("args") or [])
                or ctx.case_adt.get(case))
    return None


def _v3_fn_value_ret(surface):
    """The declared return of a function-typed binding (`g: (Int) -> Int` ->
    `Int`), or None. Calling a function VALUE (a parameter, a let-bound arrow)
    answers its declared return just as calling a module fn does; without this
    `Ok(g(1))` could not type its payload and erased it to `any`."""
    fn = _v3_split_fn_type(surface) if isinstance(surface, str) else None
    if fn is None:
        return None
    return _erase_async(fn[1]) or None


def _v3_fill_erased(surface, declared, types=None):
    """`surface` with each erased top-level `any` type argument of a built-in
    Opt/Result filled from `declared`, a type of the same family (else
    `surface` unchanged). `Ok(1)` infers `Result[Int, any]`: the error side is
    unknowable from the argument, and Go cannot leave a type argument open, so
    it is taken from where the value flows (a declared return or parameter, or
    the other operand of an `==`). With `types`, an applied generic user
    variant fills the same way (`Mb[any]` from `Mb[Int]`, issue #2471)."""
    if not (isinstance(surface, str) and isinstance(declared, str)):
        return surface
    have_v = _v3_generic_variant(surface, types)
    want_v = _v3_generic_variant(declared, types)
    if have_v is not None and want_v is not None and have_v[0] == want_v[0]:
        merged = [w if h == "any" else h for h, w in zip(have_v[2], want_v[2])]
        return f"{have_v[0]}[{', '.join(merged)}]"
    for head in ("Opt[", "Result["):
        if (surface.startswith(head) and surface.endswith("]")
                and declared.startswith(head) and declared.endswith("]")):
            have = _v3_split_generic(surface[len(head):-1])
            want = _v3_split_generic(declared[len(head):-1])
            if len(have) != len(want):
                return surface
            merged = [w if h == "any" else h for h, w in zip(have, want)]
            return f"{head}{', '.join(merged)}]"
    return surface


class _FlowHints(dict):
    """`{binding: declared type}`, first offer wins as before, plus every
    distinct declared target a binding was offered (`targets`). Only an
    untyped empty list reads `targets`: a binding handed to two different
    List types has no one Go type, so it is refused rather than declared
    as whichever flow was walked first (issue #2898). `pushed` holds the
    weaker evidence of what is pushed into a binding, consulted only when
    no declared target exists."""

    def __init__(self, body=None, keys=None):
        super().__init__()
        self.targets: dict = {}
        self.pushed: dict = {}
        # the body the hints were read from, each binding renamed to its key
        # (`_v3_binding_keys`), and `{id(let step): key}` into it
        self.body: list = body if body is not None else []
        self.keys: dict = keys or {}

    def key(self, step) -> str | None:
        """The key the hints use for the binding a `let` step declares."""
        # a copied `let` step is not in `keys`, so it falls back to keying by name
        return self.keys.get(id(step), step.get("name"))

    def offer(self, name, declared) -> bool:
        """Record `declared` as a target of `name`; True if it is new.

        `name` and `declared` are always strings: every caller reads them off
        an IR node's `name`/`id` or a declared type, and each one checks that
        before offering. A guard here for a non-string never ran, which the
        line-coverage ledger recorded as an unreachable statement.
        """
        seen = self.targets.setdefault(name, [])
        if declared not in seen:
            seen.append(declared)
        if name in self:
            return False
        self[name] = declared
        return True


def _v3_binding_keys(body, params=()) -> tuple[list, dict]:
    """A copy of `body` with every binding renamed to a key unique in it, and
    `{id(let step in body): key}`. The first binding of a name keeps it; a
    later one (`let out` in a disjoint sibling block, a second loop's `x`)
    is `name#2`, `name#3`, which no source name can spell. A reference or
    assignment takes the key of the binding in scope where it stands. A
    statement list is a scope; a `for` binds over its body, a match arm
    over itself, an arrow over its body."""
    seen = set(params)
    keys: dict = {}

    def fresh(name):
        if name not in seen:
            seen.add(name)
            return name
        n = 2
        while f"{name}#{n}" in seen:
            n += 1
        seen.add(f"{name}#{n}")
        return f"{name}#{n}"

    def bind(name, scope):
        if isinstance(name, str) and name and name != "_":
            scope[name] = fresh(name)
            return scope[name]
        return name

    def walk(node, scope):
        if isinstance(node, list):
            if node and all(isinstance(s, dict) and "step" in s for s in node):
                inner = dict(scope)
                return [walk_step(s, inner) for s in node]
            return [walk(x, scope) for x in node]
        if not isinstance(node, dict):
            return node
        if node.get("kind") == "arrow":
            inner = dict(scope)
            copy = {k: walk(v, scope) for k, v in node.items()
                    if k not in ("params", "captures", "body")}
            copy["captures"] = [scope.get(c, c) for c in node.get("captures") or []]
            copy["params"] = [bind(p, inner) for p in node.get("params") or []]
            copy["body"] = walk(node.get("body"), inner)
            return copy
        if "step" not in node and isinstance(node.get("bind"), str):
            inner = dict(scope)  # a match arm, bound over its body
            copy = {"bind": bind(node["bind"], inner)}
            copy.update({k: walk(v, inner) for k, v in node.items() if k != "bind"})
            return copy
        copy = {k: walk(v, scope) for k, v in node.items()}
        if node.get("kind") == "var" and node.get("name") in scope:
            copy["name"] = scope[node["name"]]
        return copy

    def walk_step(step, scope):
        kind = step.get("step")
        if kind == "for":
            inner = dict(scope)
            copy = {"iterable": walk(step.get("iterable"), scope)}
            copy["bind"] = bind(step.get("bind"), inner)
            copy.update({k: walk(v, inner) for k, v in step.items()
                         if k not in ("iterable", "bind")})
            return copy
        copy = walk(step, scope)
        if kind in ("let", "var"):
            copy["name"] = bind(step.get("name"), scope)
            keys[id(step)] = copy["name"]
        elif kind == "assign" and step.get("name") in scope:
            copy["name"] = scope[step["name"]]
        return copy

    return walk(list(body or []), {}), keys


def _v3_flow_hints(body, ret_type, ctx) -> dict:
    """`{binding: declared type}` for each local a function body hands on
    whole: `return x` flows into the declared return, and `f(x)` into `f`'s
    declared parameter. A `let` whose built-in Opt/Result value left a type
    argument erased fills it from here, so `let r = Ok(1); return r` declares
    `r` as the function's `RevlResult[int64, string]` rather than the
    `RevlResult[int64, any]` Go would refuse to return.

    The hints are keyed by binding, not by name: two `let out` in disjoint
    sibling blocks are two bindings (issue #2915), so the body is read with
    each binding renamed to its own key (`_v3_binding_keys`)."""
    body, keys = _v3_binding_keys(body, ctx.var_types)
    hints = _FlowHints(body, keys)
    # `{id(record literal): declared type}` for a literal a declared type
    # names: the returned one, a call argument, a field of a record already
    # resolved. A field-set several records share is read through it.
    targets: dict = {}

    def walk() -> None:
        for node in _v3_walk_nodes(body):
            if node.get("step") == "return" and ret_type:
                expr = node.get("expr")
                if isinstance(expr, dict) and expr.get("kind") == "var":
                    hints.offer(expr.get("name"), ret_type)
                elif isinstance(expr, dict) and expr.get("kind") == "record":
                    targets[id(expr)] = ret_type
            if node.get("kind") == "call":
                callee = node.get("callee") or {}
                name = callee.get("name") if callee.get("kind") == "var" else None
                params = (ctx.function_params.get(name)
                          or ctx.extern_params.get(name) or [])
                generic = _go_v3_generic_call(name, node.get("args") or [], ctx,
                                              node.get("expected"))
                if generic is not None:
                    # issue #2495: a generic callee's `T` is no flow target; the
                    # instantiation the other arguments bind is
                    params = generic[0]
                for arg, declared in zip(node.get("args") or [], params):
                    if (isinstance(arg, dict) and arg.get("kind") == "var"
                            and isinstance(declared, str)):
                        hints.offer(arg.get("name"), declared)
                    elif (isinstance(arg, dict) and arg.get("kind") == "record"
                            and isinstance(declared, str)):
                        targets[id(arg)] = declared
            if node.get("kind") == "adt":
                # a literal handed to a variant case is built as its payload
                payload = ctx.case_payload.get(node.get("case"))
                args = node.get("args") or []
                if (isinstance(payload, str) and len(args) == 1
                        and isinstance(args[0], dict)
                        and args[0].get("kind") == "record"):
                    targets[id(args[0])] = payload
            if node.get("kind") == "record":
                # `{ texts: texts }` hands `texts` to the record's declared field
                fields = node.get("fields") or []
                raw = ctx.find_record([k for k, _ in fields], targets.get(id(node)))
                declared = (ctx.types.get(raw) or {}).get("fields") or {} if raw else {}
                for key, value in fields:
                    if _local_ref(value) and isinstance(declared.get(key), str):
                        hints.offer(_local_ref(value), declared[key])
                    elif (isinstance(value, dict) and value.get("kind") == "record"
                            and isinstance(declared.get(key), str)):
                        targets[id(value)] = declared[key]
            if node.get("step") == "let" and _is_record_literal(node.get("value")):
                # a literal bound to a local takes the one record that local
                # is handed on to; a local handed to two is left unnamed
                offered = hints.targets.get(node.get("name"), [])
                if (len(offered) == 1 and isinstance(offered[0], str)
                        and id(node["value"]) not in targets):
                    targets[id(node["value"])] = offered[0]

    def flows() -> None:
        _flow_through_assigns(body, hints)
        saved = ctx.var_types
        ctx.var_types = dict(saved)
        try:
            _push_evidence(body, hints, lambda n: _go_v3_infer_type(n, ctx),
                           ctx.var_types, ctx.types)
        finally:
            ctx.var_types = saved

    def size() -> int:
        return sum(len(v) for v in hints.targets.values()) + len(hints.pushed)

    # A hand-on can appear only once an outer literal is named, and that
    # naming can itself rest on an earlier hand-on, so read the body until no
    # new offer appears, then name every literal again from the settled hints:
    # a local that ends up handed to two records must not keep the first.
    # The offers only grow and are bounded (locals times declared types), and
    # each pass settles at least one more level of nesting, so the loop ends
    # after at most one pass per node of the body; a body that runs past that
    # is refused rather than named from unsettled facts.
    passes = sum(1 for _ in _v3_walk_nodes(body)) + 2
    for _ in range(passes):
        before = size()
        walk()
        flows()
        if size() == before:
            break
    else:
        raise EmitError(
            "the record hand-ons of this function do not settle; name the "
            "record each literal builds")
    targets.clear()
    walk()
    return hints


def _is_empty_list(node) -> bool:
    return (isinstance(node, dict) and node.get("kind") == "list"
            and not node.get("items"))


def _is_record_literal(node) -> bool:
    return isinstance(node, dict) and node.get("kind") == "record"


def _list_pin(node):
    """The `List[T]` an annotated `var x: List[T] = []` threads onto its
    itemless literal, else None."""
    pin = node.get("expected") if _is_empty_list(node) else None
    return pin if isinstance(pin, str) and pin.startswith("List[") else None


def _push_evidence(body, hints, infer, scratch, types) -> None:
    """Record in `hints.pushed` what each `acc = acc.push(x)` pushes: a List
    of `x`'s type; and offer the type of any other value assigned to a
    binding (`out = xs`) as one of its declared targets. The body's locals are typed forward in document order (a
    loop variable from its iterable, a `let` from its value) into `scratch`,
    a copy of the parameter types that `infer` reads, the same forward pass
    the ts tier runs. An empty-list `let` is skipped: its type is the
    question being answered."""
    for node in _v3_walk_nodes(body):
        step = node.get("step")
        if (node.get("kind") == "builtin" and node.get("method") == "push"
                and len(node.get("args") or []) == 1
                and _local_ref(node["args"][0])):
            # `xs.push(row)` hands a local to `xs`'s declared element type
            elem = _v3_push_elem(node, infer, types)
            if elem is not None:
                hints.offer(_local_ref(node["args"][0]), elem)
        if step == "for" and isinstance(node.get("bind"), str):
            it = infer(node.get("iterable"))
            if isinstance(it, str) and it.startswith("List[") and it.endswith("]"):
                scratch.setdefault(node["bind"], it[5:-1])
        elif (step in ("let", "var") and isinstance(node.get("name"), str)
                and _list_pin(node.get("value"))):
            scratch.setdefault(node["name"], _list_pin(node["value"]))
        elif (step == "let" and isinstance(node.get("name"), str)
                and not _is_empty_list(node.get("value"))):
            t = infer(node.get("value"))
            if isinstance(t, str) and not _v3_has_any(t):
                scratch.setdefault(node["name"], t)
        value = node.get("value") if step == "assign" else None
        if (isinstance(value, dict) and value.get("kind") == "builtin"
                and value.get("method") == "push"
                and _local_ref(value.get("target")) == node.get("name")
                and value.get("args")):
            elem = infer(value["args"][0])
            if isinstance(elem, str) and not _v3_has_any(elem):
                hints.pushed.setdefault(node.get("name"), f"List[{elem}]")
        elif _self_concat(node) is not None:
            # `out = out.concat(["a"])` fills `out` with a list of the
            # argument's type, as a push of its elements would (issue #2918)
            t = infer(_self_concat(node))
            if (isinstance(t, str) and t.startswith("List[") and t.endswith("]")
                    and not _v3_has_any(t)):
                hints.pushed.setdefault(node.get("name"), t)
        elif (isinstance(value, dict) and not _is_empty_list(value)
                and isinstance(node.get("name"), str)):
            # `out = xs`: Go assigns only between identical types, so the
            # source's type is a declared target of `out` like a return is
            t = infer(value)
            if (isinstance(t, str) and t.startswith("List[") and t.endswith("]")
                    and not _v3_has_any(t)):
                hints.offer(node["name"], t)


def _self_concat(step):
    """The argument of an `out = out.concat(arg)` assignment, else None."""
    value = step.get("value") if step.get("step") == "assign" else None
    if (isinstance(value, dict) and value.get("kind") == "builtin"
            and value.get("method") == "concat"
            and _local_ref(value.get("target")) == step.get("name")
            and len(value.get("args") or []) == 1):
        return value["args"][0]
    return None


def _local_ref(node):
    """The local a bare reference names (`{"kind": "var", "name"}` on the
    pure tier, `{"kind": "name", "id"}` in a component body), else None."""
    if isinstance(node, dict) and node.get("kind") in ("var", "name"):
        return node.get("name") or node.get("id")
    return None


def _flow_through_assigns(body, hints) -> None:
    """Extend `hints` across `out = res`: it hands `res` on to wherever `out`
    goes, and Go assigns only between identical types, so `res` is declared
    as `out` is (stdlib `list_sort` builds each pass in `res` and rebinds
    `out` to it). Iterated, since a chain can be written in any order."""
    # `let ps = xs` is the same hand-on: `ps` takes whatever type `xs` has
    aliases = [(n.get("name"), _local_ref(n.get("value")), False)
               for n in _v3_walk_nodes(body)
               if n.get("step") in ("assign", "let") and _local_ref(n.get("value"))]
    # `out = out.concat(more)` hands `more` on as `out` is
    aliases += [(n.get("name"), _local_ref(_self_concat(n)), False)
                for n in _v3_walk_nodes(body) if _local_ref(_self_concat(n))]
    # `out = out.push(row)` hands `row` on as one element of `out`
    aliases += [(_local_ref(n.get("target")), _local_ref(n["args"][0]), True)
                for n in _v3_walk_nodes(body)
                if n.get("kind") == "builtin" and n.get("method") == "push"
                and _local_ref(n.get("target")) and n.get("args")
                and _local_ref(n["args"][0])]
    changed = True
    while changed:
        changed = False
        for target, source, element in aliases:
            if target not in hints:
                continue
            want = hints[target]
            if element:
                if not (isinstance(want, str) and want.startswith("List[")
                        and want.endswith("]")):
                    continue
                want = want[5:-1]
            if hints.offer(source, want):
                changed = True


def _method_flow_hints(body, ret_surface, env) -> dict:
    """`{binding: declared type}` for a provide-method body: `return x` flows
    into the service method's declared return, then on through assignments;
    what is pushed is recorded as on the pure tier."""
    hints = _FlowHints()
    if isinstance(ret_surface, str):
        for node in _v3_walk_nodes(body):
            if node.get("step") == "return" and _local_ref(node.get("expr")):
                hints.offer(_local_ref(node.get("expr")), ret_surface)
    _flow_through_assigns(body, hints)
    saved = env.var_types
    env.var_types = dict(saved)
    try:
        _push_evidence(body, hints, lambda n: _comp_infer(n, env), env.var_types,
                       _V3_TYPES or {})
    finally:
        env.var_types = saved
    return hints


def _go_v3_generic_call(name, arg_nodes, ctx: _V3GoCtx, expected=None):
    """For a call to a generic function (issue #2495): the parameter types
    with each type parameter replaced by what the arguments bind it to, the
    binding itself, and the callee's type parameters; else None.

    A parameter nothing binds becomes `any`, as an unpinned Opt/Result
    parameter does: Go infers a type argument from a typed argument, never
    from where the result flows. A type parameter the arguments leave unbound
    is then bound from `expected`, the type the result flows into (a `let`
    annotation, a parameter, a return), by unifying the declared return
    against it (issue #2545); `_go_v3_explicit_instantiation` writes that
    binding at the call, since Go never infers it."""
    tparams = ctx.function_tparams.get(name) if name else None
    if not tparams:
        return None
    params = ctx.function_params.get(name) or []
    bound: dict = {}
    for pattern, arg in zip(params, arg_nodes):
        actual = _go_v3_infer_type(arg, ctx)
        if isinstance(actual, str) and not _v3_mentions_any(actual, tparams):
            _v3_unify(pattern, actual, tparams, bound)
    if isinstance(expected, str) and any(t not in bound for t in tparams):
        # the expected type is spelled in the CALLER's scope, so a `T` in it
        # is the enclosing function's own type parameter, which Go accepts
        # as a type argument (`empty[T]()`)
        _v3_unify(ctx.function_ret.get(name), expected, tparams, bound)
    mapping = {t: bound.get(t, "any") for t in tparams}
    return [_v3_subst(p, mapping) for p in params], mapping, tparams


def _go_v3_explicit_instantiation(name, generic, ctx: _V3GoCtx) -> str:
    """`[int64]` for a call whose callee has a type parameter only its return
    mentions (`fn empty[T]() -> List[T]`), once the expected type binds it;
    else "" (issue #2545).

    Go infers a type argument from the arguments only, so such a call is
    `cannot infer T` without the list. The list runs up to the last
    return-only parameter (Go infers the trailing rest) and is written only
    when every parameter in it is bound; otherwise the call is left as it was
    and go still refuses it by name."""
    if generic is None:
        return ""
    _, mapping, tparams = generic
    params = ctx.function_params.get(name) or []
    only = [t for t in tparams if not any(_v3_mentions_any(p, [t]) for p in params)]
    if not only:
        return ""
    prefix = tparams[: max(tparams.index(t) for t in only) + 1]
    if any(mapping.get(t, "any") == "any" for t in prefix):
        return ""
    return "[" + ", ".join(_go_v3_type(mapping[t], ctx.types) for t in prefix) + "]"


def _v3_mentions_any(surface, names) -> bool:
    """Does the surface type name one of `names` as a whole word?"""
    return isinstance(surface, str) and any(
        w in names for w in _V3_TYPE_WORD.findall(surface))


def _go_v3_typed_generic_arg(arg_node, rendered: str, declared, tparams) -> str:
    """An `Int` literal passed where a generic callee's parameter is a bare
    type parameter is spelled `int64(1)`: Go infers a type argument from an
    untyped constant as `int`, which is not the `int64` a revl `Int` is, and
    `id(1)` would not return an `int64` (issue #2495). Every other literal
    already defaults to the type revl lowers it to."""
    if not (isinstance(declared, str) and declared.strip() in tparams):
        return rendered
    node = arg_node
    if (isinstance(node, dict) and node.get("kind") == "lit"
            and isinstance(node.get("value"), int)
            and not isinstance(node.get("value"), bool)
            and not node.get("widen")):
        return f"int64({rendered})"
    return rendered


def _go_v3_infer_ctor(case, arg_nodes, ctx):
    """Surface type of a built-in Opt/Result construction, when the argument
    reveals the element type — `Some(7)` -> `Opt[Int]`. None stays unknown
    (`Opt[any]`) since a bare `None` carries no element (item 280)."""
    if case in ("Some", "None"):
        el = _go_v3_infer_type(arg_nodes[0], ctx) if arg_nodes else None
        return f"Opt[{el or 'any'}]"
    el = _go_v3_infer_type(arg_nodes[0], ctx) if arg_nodes else None
    if case == "Ok":
        return f"Result[{el or 'any'}, any]"
    return f"Result[any, {el or 'any'}]"


_V3_GO_BIN_OPS = {
    "==": "==", "===": "==", "!=": "!=", "!==": "!=",
    "<": "<", ">": ">", "<=": "<=", ">=": ">=",
    "+": "+", "-": "-", "*": "*", "/": "/", "%": "%", "&&": "&&", "||": "||",
    # Int32 bitwise operators (item 366, docs/arithmetic.md). `& | ^` are native
    # on int32. The shifts are rendered specially (`_go_v3_expr`): Go does NOT
    # mask the shift count (`1 << 32` is 0, not 1) and panics on a negative
    # signed count, so the count is taken as `uint32(n) & 31` to match the
    # spec's mod-32 rule and wasm/JS.
    "&": "&", "|": "|", "^": "^", "<<": "<<", ">>": ">>",
}

_V3_GO_ATOMIC = {"var", "name", "lit", "call", "field", "index", "builtin"}

# Types Go can compare with `==` without it being either wrong or a compile
# error. Everything else (records, lists, ADTs, Opt/Result) goes through
# revlEq.
_GO_SCALARS = {"Int", "Int32", "Float", "Str", "Bool"}


def _v3_has_any(surface) -> bool:
    """Whether a surface type contains an erased `any` component — a whole-word
    match so a user type whose name merely embeds the letters (e.g. `Company`)
    is not mistaken for one. Used to pick the fully concrete operand of an
    equality so both sides emit the same generic instantiation (item 302)."""
    return bool(isinstance(surface, str) and re.search(r"\bany\b", surface))


def _go_v3_is_interface(surface, types) -> bool:
    """Whether a revl surface type needs discriminated `match` handling here.

    True for the sum types whose `match` is more than a wildcard: a declared
    user variant -> its `is<Name>()` interface (still type-switched), and
    Opt[T] / Result[T,E], which are now two-value STRUCTS rather than
    interfaces (item 434 (d)) but are STILL included here: their match
    discriminates on `.Ok` (`_go_v3_match_opt` / `_go_v3_match_result`), so
    they must NOT be routed to the concrete-scrutinee wildcard shortcut, and
    their `let` binding holds the declared `RevlOpt[T]` / `RevlResult[T,E]`
    type rather than an inferred case shape (item 280).
    Records, lists, maps and scalars lower to plain concrete Go values.
    """
    if not isinstance(surface, str):
        return False
    s = surface.strip()
    if s == "any":  # Go's empty interface — a type-switch on it is legal
        return True
    if (s.startswith("Opt[") and s.endswith("]")) or (
            s.startswith("Result[") and s.endswith("]")):
        return True
    if _v3_generic_variant(s, types) is not None:
        return True  # an applied generic user variant `Mb[Int]` (issue #2471)
    spec = types.get(s)
    return bool(spec) and spec.get("kind") == "variant"


def _go_v3_lit(node: dict, ctx: "_V3GoCtx | None" = None) -> str:
    value = node.get("value")
    if value is True:
        return "true"
    if value is False:
        return "false"
    if value is None:
        return "nil"
    if isinstance(value, str):
        return _go_string(value)
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        # Through `revlF`, so the literal is not a Go expression Go will fold.
        # Typing it `float64(..)` stopped the arbitrary-precision UNTYPED fold
        # that made `0.1 + 0.2` exactly 0.3 (docs/arithmetic.md) — but a TYPED
        # constant expression is still folded exactly, and a Go constant has
        # neither a signed zero nor an infinity. So
        # `(float64(0.0) - float64(1.0)) * float64(0.0)` folded to `+0` where
        # every other tier computes `-0.0`, and `float64(1e308) *
        # float64(10.0)` was `constant 1e+309 overflows float64`, a compile
        # error in the emitted package where IEEE (and the other five tiers)
        # give `+Inf` (issue #721). A call is not a constant expression, so the
        # arithmetic around it is ordinary runtime float64 — the move `revlDiv`
        # already makes for `/`.
        if ctx is not None:
            ctx.needs_float_lit = True
        return f"revlF({_finite_float(value)!r})"
    raise EmitError(f"unsupported v3 literal: {node!r}")


def _go_v3_applied_variant(ctx: _V3GoCtx, case: str, expected, arg_nodes=None):
    """The instantiation (`Mb[Int]`) a construction of `case` builds, when its
    variant is generic (issue #2471), else None. The type arguments come from
    the flow target when it names the same variant, else from the payload
    argument; a parameter neither pins stays `any`, as a bare `None` does."""
    adt = ctx.case_adt.get(case)
    generic = _v3_generic_variant(adt, ctx.types)
    if generic is None:
        return None
    head, params, args = generic
    bound: dict = {}
    want = _v3_generic_variant(expected, ctx.types)
    if want is not None and want[0] == head:
        bound.update({p: a for p, a in zip(params, want[2]) if a != "any"})
    payload = ctx.case_payload.get(case)
    if arg_nodes and payload is not None:
        _v3_unify(payload, _go_v3_infer_type(arg_nodes[0], ctx), params, bound)
    return f"{head}[{', '.join(bound.get(p) or 'any' for p in params)}]"


def _go_v3_type_args(instance, types) -> str:
    """`[int64]` for the instantiation `Mb[Int]`, `""` for a non-generic type:
    the suffix a case struct takes (`MbJj[int64]`)."""
    generic = _v3_generic_variant(instance, types)
    if generic is None:
        return ""
    rendered = _go_v3_type(instance, types)
    return rendered[len(_v3_ident(generic[0], "type name")):]


def _go_v3_variant_payload(ctx: _V3GoCtx, case: str, expected, arg_nodes=None):
    """The payload surface of `case` at this construction, with a generic
    variant's parameters substituted (`T` -> `Int` for `Mb[Int]`)."""
    payload = ctx.case_payload.get(case)
    instance = _go_v3_applied_variant(ctx, case, expected, arg_nodes)
    if instance is None:
        return payload
    _head, params, args = _v3_generic_variant(instance, ctx.types)
    return _v3_subst(payload, dict(zip(params, args)))


def _go_v3_construct(ctx: _V3GoCtx, case: str, arg_renders: list, expected,
                     arg_nodes=None):
    """Render an ADT/Opt/Result construction from a case name + rendered args.

    `arg_nodes` are the unrendered argument expressions, used to recover the
    concrete element type of a built-in `Some`/`Ok`/`Err` when no expected
    Opt/Result type pins it — so `Some(7)` is `RevlOpt[int64]{..}`, not the
    `RevlOpt[any]` that later defeats a structural equality (item 280/302)."""
    adt = ctx.case_adt.get(case)
    if adt is not None:
        # user variant: `<Variant><Case>{...}`, instantiated when generic
        payload = ctx.case_payload.get(case)
        struct = f"{_v3_ident(adt, 'type name')}{case}"
        instance = _go_v3_applied_variant(ctx, case, expected, arg_nodes)
        _v3_refuse_unbound(instance, case, ctx.types)
        struct += _go_v3_type_args(instance, ctx.types)
        if payload is None:
            if arg_renders:
                raise EmitError(f"variant case `{case}` takes no payload")
            return f"{struct}{{}}"
        if len(arg_renders) != 1:
            raise EmitError(f"variant case `{case}` takes exactly one payload")
        return f"{struct}{{Value: {arg_renders[0]}}}"
    # built-in Opt / Result — need the type arguments from the expected type.
    exp = (expected or "").strip() if isinstance(expected, str) else ""
    if case in ("Some", "None"):
        if exp.startswith("Opt[") and exp.endswith("]"):
            inner = exp[4:-1]
        elif case == "Some" and arg_nodes:
            # No expected Opt type at this site: recover the element type from
            # the argument so `Some(7)` keeps its `int64` and a later
            # type-switch on the concrete case still matches (item 280).
            inner = _go_v3_infer_type(arg_nodes[0], ctx) or "any"
        else:
            inner = "any"
        got = _go_v3_type(inner, ctx.types) or "any"
        if case == "None":
            if arg_renders:
                raise EmitError("`None` takes no arguments")
            # item 434 (d): the zero value of the two-value struct (Ok false).
            return f"RevlOpt[{got}]{{}}"
        return f"RevlOpt[{got}]{{Value: {arg_renders[0]}, Ok: true}}"
    if case in ("Ok", "Err"):
        if exp.startswith("Result[") and exp.endswith("]"):
            ok, err = _v3_split_generic(exp[7:-1])
        elif arg_nodes:
            # Only the present side's type is knowable from the argument; the
            # other stays `any`. Enough to keep a matched concrete case aligned.
            got_side = _go_v3_infer_type(arg_nodes[0], ctx) or "any"
            ok, err = (got_side, "any") if case == "Ok" else ("any", got_side)
        else:
            ok, err = "any", "any"
        got_ok = _go_v3_type(ok, ctx.types) or "any"
        got_err = _go_v3_type(err, ctx.types) or "any"
        payload = arg_renders[0] if arg_renders else ""
        # item 434 (d): the two-value struct. Ok sets OkV and the flag; Err
        # sets ErrV and leaves the flag false. Both type params stay pinned to
        # the concrete pair (item 280/302) so reflect.DeepEqual aligns.
        if case == "Ok":
            return f"RevlResult[{got_ok}, {got_err}]{{OkV: {payload}, Ok: true}}"
        return f"RevlResult[{got_ok}, {got_err}]{{ErrV: {payload}}}"
    raise EmitError(f"unknown ADT constructor {case!r}")


def _go_v3_expr(node, ctx: _V3GoCtx, expected=None) -> str:
    if not isinstance(node, dict) or "kind" not in node:
        raise EmitError(f"malformed v3 expression: {node!r}")
    # An implicit Int -> Float coercion site (docs/arithmetic.md): go's
    # untyped-constant rule used to absorb it silently; the marker makes the
    # conversion explicit in the emitted source.
    if node.get("widen") == "Float":
        inner = {k: v for k, v in node.items() if k != "widen"}
        if inner.get("kind") == "lit" and isinstance(inner.get("value"), int) \
                and not isinstance(inner.get("value"), bool):
            # An Int LITERAL widened to Float: `float64(3)` is still a Go
            # constant, so arithmetic around it keeps the constant semantics
            # the `revlF` note below is about. Go through the same helper.
            ctx.needs_float_lit = True
            return f"revlF({inner['value']})"
        return f"float64({_go_v3_expr(inner, ctx, expected)})"
    # An Int32 -> Int widening site (docs/arithmetic.md): int32 does not
    # implicitly convert to int64 in Go, so the lossless widening is spelled
    # out where the frontend marked it.
    if node.get("widen") == "Int":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"int64({_go_v3_expr(inner, ctx, expected)})"
    kind = node["kind"]

    if kind in ("decode", "encode") and "type" in node:
        return _go_codec_call(node, ctx)  # issue #3611

    if kind == "lit":
        return _go_v3_lit(node, ctx)

    if kind in ("var", "name"):
        name = node.get("name") or node.get("id")
        if name == "None":
            # A bare `None` (returned, annotated, or passed) is the built-in
            # Opt constructor, not an identifier — it must lower to a typed
            # RevlNone, picking up the element type from the flow target
            # (item 280); without this it emitted `None`, an undefined ident.
            return _go_v3_construct(ctx, "None", [], expected)
        if name in ctx.case_adt and not (node.get("args") is not None):
            # bare nullary variant reference is not expected in the fixtures;
            # constructions arrive as `adt`. Fall through to a plain ident.
            pass
        return _v3_ident(name, "name")

    if kind == "adt":
        arg_nodes = node.get("args") or []
        payload = _go_v3_variant_payload(ctx, node["case"], expected, arg_nodes)
        args = [_go_v3_expr(a, ctx, payload) for a in arg_nodes]
        return _go_v3_construct(ctx, node["case"], args, expected,
                                arg_nodes=arg_nodes)

    if kind == "bin":
        op = node.get("op")
        if op == "??":
            ctx.used_stdlib = True  # revlOptOr lives in the opt preamble
            left = _go_v3_expr(node["left"], ctx)
            right = _go_v3_expr(node["right"], ctx)
            return f"revlOptOr({left}, {right})"
        go_op = _V3_GO_BIN_OPS.get(op)
        if go_op is None:
            raise EmitError(f"unsupported v3 binary operator {op!r}")
        if op in ("==", "===", "!=", "!=="):
            # revl has ONE equality and it is structural (syntax-2.0 §3.4).
            # Go `==` is value equality for comparable structs but a *compile
            # error* on slices ("slice can only be compared to nil"), so a
            # record holding a List is not comparable at all. Scalars keep the
            # native operator; everything else goes through revlEq.
            lt = _go_v3_infer_type(node.get("left"), ctx)
            rt = _go_v3_infer_type(node.get("right"), ctx)
            if not (lt in _GO_SCALARS and rt in _GO_SCALARS):
                # Element-type recovery across the two operands (item 302, the
                # value-level sibling of 280). revlEq is reflect.DeepEqual,
                # which is FALSE across two different generic instantiations:
                # a bare `Err("")` / `None` / `[]` erases to
                # RevlResult[any, string] / RevlOpt[any] / []any, and DeepEqual
                # against the other side's concrete RevlResult[int64, string] /
                # RevlOpt[string] / []string reports unequal even though the
                # values match on py. Pin BOTH sides to whichever operand type
                # is fully concrete (no `any`), so equal values emit as the
                # identical Go type. A construction/empty-list renderer only
                # honours an expected pin whose shape matches, so threading the
                # chosen type into the concrete side (e.g. a `probe()` call) is
                # a no-op there.
                exp = None
                for cand in (lt, rt):
                    if isinstance(cand, str) and not _v3_has_any(cand):
                        exp = cand
                        break
                if exp is None:
                    # Neither side is fully concrete (`Ok(g(2)) == Ok(2)`):
                    # fill each side's erased type arguments from the other,
                    # so both still emit as ONE instantiation.
                    merged = _v3_fill_erased(lt, rt, ctx.types)
                    if merged != lt or merged != rt:
                        exp = merged
                left = _go_v3_expr(node["left"], ctx, exp)
                right = _go_v3_expr(node["right"], ctx, exp)
                ctx.needs_reflect = True
                call = f"revlEq({left}, {right})"
                return call if op in ("==", "===") else f"(!{call})"
        # Scalar equality and every non-equality operator: render operands
        # plainly. (Non-scalar equality returned above with element-type
        # recovery threaded into both sides.)
        left = _go_v3_expr(node["left"], ctx)
        right = _go_v3_expr(node["right"], ctx)
        return _binop(op, left, right, node.get("operands"), _V3BinCtx(node, ctx))

    if kind == "un":
        operand = _go_v3_expr(node.get("operand"), ctx)
        if node.get("op") == "!":
            return f"(!{operand})"
        if node.get("op") == "~":
            # Int32 bitwise complement (item 366): Go spells bitwise NOT as the
            # unary `^`. A bit op, so it never traps.
            return f"(^{operand})"
        if node.get("op") == "-":
            if node.get("operands") == "Int":
                ctx.needs_overflow = True
                return f"revlSub(0, {operand})"
            if node.get("operands") == "Int32":
                ctx.needs_overflow32 = True
                return f"revlSubI32(0, {operand})"
            return f"(-{operand})"
        raise EmitError(f"unsupported v3 unary operator {node.get('op')!r}")

    if kind == "call":
        callee = node.get("callee") or {}
        arg_nodes = node.get("args") or []
        cname = callee.get("name") if callee.get("kind") == "var" else None
        is_ctor = cname in ctx.case_adt or cname in ("Some", "None", "Ok", "Err")
        # For an ordinary fn/extern call, flow each declared parameter type into
        # its argument so a bare `None`, an empty list, or a `Some(literal)` in
        # argument position lands as the callee's concrete element type, not the
        # erased default (item 280). Constructor args take their type from the
        # construction's own expected instead.
        param_types = None
        generic = None
        if cname in ctx.case_adt:
            param_types = [_go_v3_variant_payload(ctx, cname, expected, arg_nodes)]
        elif cname and not is_ctor:
            param_types = (ctx.function_params.get(cname)
                           or ctx.extern_params.get(cname))
            generic = _go_v3_generic_call(cname, arg_nodes, ctx,
                                          node.get("expected") or expected)
            if generic is not None:
                param_types = generic[0]
        arg_renders = []
        for i, a in enumerate(arg_nodes):
            exp = param_types[i] if param_types and i < len(param_types) else None
            rendered = _go_v3_expr(a, ctx, exp)
            if generic is not None:
                rendered = _go_v3_typed_generic_arg(
                    a, rendered, (ctx.function_params.get(cname) or [None] * (i + 1))[i],
                    generic[2])
            arg_renders.append(rendered)
        if is_ctor:
            return _go_v3_construct(ctx, cname, arg_renders, expected,
                                    arg_nodes=arg_nodes)
        host = _v3_host_constructor(callee, ctx)
        if host is not None:
            return f"{host}({', '.join(arg_renders)})"
        callee_src = _go_v3_expr(callee, ctx)
        # issue #2545: a return-only type parameter is written at the call
        callee_src += _go_v3_explicit_instantiation(cname, generic, ctx)
        return f"{callee_src}({', '.join(arg_renders)})"

    if kind == "field":
        target_node = node.get("target")
        target = _go_v3_expr(target_node, ctx)
        if target_node.get("kind") not in _V3_GO_ATOMIC:
            target = f"({target})"
        return f"{target}.{_v3_field_ident(node.get('name'))}"

    if kind == "index":
        target_node = node.get("target")
        target = _go_v3_expr(target_node, ctx)
        if target_node.get("kind") not in _V3_GO_ATOMIC:
            target = f"({target})"
        if node.get("key_type") is not None:
            # Go's subscript is type-directed, so `m[k]` already reached the
            # right entry on a hit — but a MISS answers the value type's ZERO
            # VALUE, silently, where every other tier faults (issue #957). Route
            # it through the helper so the miss is the same fault here.
            return f"revlMapIndex({target}, {_go_v3_expr(node.get('index'), ctx)})"
        if _go_v3_type(_go_v3_infer_type(target_node, ctx), ctx.types) == "any":
            # issue #1356: `v[k]` where `v` is statically `Any`. Go's index
            # operator is type-directed and an interface value has none, so
            # this emitted a bare `v[k]` that did not compile. Reflection is
            # the faithful lowering: the same read python and typescript
            # make on a value whose shape only the runtime knows.
            ctx.needs_reflect = True
            ctx.needs_any_index = True
            return f"revlAnyIndex({target}, {_go_v3_expr(node.get('index'), ctx)})"
        return f"{target}[{_go_v3_expr(node.get('index'), ctx)}]"

    if kind == "len":
        # `xs.length` in a pure fn body lowers to the `len` node (the frontend
        # spells the same access as a `field` in component positions). Go's
        # `len()` is bytes on a string, and revl length is code points, so the
        # sized-value helpers from _V3_STDLIB_PREAMBLE are used — the same
        # dispatch the `length` builtin already makes.
        ctx.used_stdlib = True
        target_node = node.get("target")
        target = _go_v3_expr(target_node, ctx)
        rt = _go_v3_infer_type(target_node, ctx)
        return f"revlStrLen({target})" if rt == "Str" else f"revlListLen({target})"

    if kind == "record_update":
        # functional record update (docs/records.md §2): a copy of the base
        # with the named fields replaced. Go structs are values, so `_r :=
        # base` is the copy: the base is evaluated once, then each replacement
        # left to right, inside an IIFE so the update stays an expression. The
        # base's record type names the struct and types each replacement.
        base_node = node.get("base")
        raw_type = _go_v3_infer_type(base_node, ctx) or expected
        spec = ctx.types.get(raw_type) if isinstance(raw_type, str) else None
        if not spec or spec.get("kind") != "record":
            raise EmitError(
                "functional record update needs the base's declared record "
                "type, which this position does not name - bind the base to "
                "a typed local first")
        field_types = spec.get("fields") or {}
        assigns = "".join(
            f"_r.{_v3_field_ident(k)} = {_go_v3_expr(v, ctx, field_types.get(k))}; "
            for k, v in node.get("updates") or [])
        return (f"func() {_go_v3_type(raw_type, ctx.types)} {{ _r := "
                f"{_go_v3_expr(base_node, ctx)}; {assigns}return _r }}()")

    if kind == "record":
        fields = node.get("fields") or []
        raw_type = ctx.resolve_record([k for k, _ in fields], expected)
        type_name = _v3_ident(raw_type, "type name")
        field_types = ctx.types[raw_type].get("fields") or {}
        body = ", ".join(
            f"{_v3_field_ident(k)}: {_go_v3_expr(v, ctx, field_types.get(k))}"
            for k, v in fields
        )
        return f"{type_name}{{{body}}}"

    if kind == "list":
        elem = None
        # The flow target pins the element type; when the call site gives none,
        # fall back to the annotation the frontend threaded onto the node
        # (`let xs: List[T] = []`, roadmap 76b) — the only source for an *empty*
        # list, which otherwise erased to `[]any` (item 280).
        pin = expected if isinstance(expected, str) else node.get("expected")
        if isinstance(pin, str) and pin.startswith("List[") and pin.endswith("]"):
            elem = pin[5:-1]
        items = node.get("items") or []
        if elem is None and items:
            elem = _v3_list_elem([_go_v3_infer_type(it, ctx) for it in items],
                                 ctx.types)
        go_elem = _go_v3_type(elem, ctx.types) if elem else "any"
        rendered = ", ".join(_go_v3_expr(it, ctx, elem) for it in items)
        return f"[]{go_elem}{{{rendered}}}"

    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map). Go infers composite
        # literals positionally, never from later use, so an unpinned empty
        # map is refused rather than emitted as non-compiling Go — the same
        # honesty as an untyped empty list on tiers that cannot infer it. The
        # pin is the expected Map type: a typed fn return/parameter, or the
        # annotated `let/var x: Map[K, V] = Map.empty()` the frontend threads
        # onto the node as `expected` (roadmap 76b).
        if expected is None:
            expected = node.get("expected")
        if isinstance(expected, str) and expected.startswith("Map[") and expected.endswith("]"):
            k, v = _v3_split_generic(expected[4:-1])
            return f"map[{_go_v3_type(k, ctx.types)}]{_go_v3_type(v, ctx.types)}{{}}"
        raise EmitError(
            "an untyped empty Map needs an expected Map type on this tier "
            "(Go infers literals positionally, not from later use) - pin it "
            "via a typed fn return, or an annotated `let`/`var` "
            "declaration (the positions this tier actually reads)")

    if kind == "arrow":
        names = node.get("params") or []
        declared = list(node.get("param_types") or [])
        declared += [None] * (len(names) - len(declared))
        # Untyped lambda parameters (`v => v + 1`) would default to `any`, on
        # which arithmetic will not type-check. Recover a type from how the
        # parameter is used in the body before falling back.
        for pi, (pname, ptype) in enumerate(zip(names, declared)):
            if ptype is None:
                declared[pi] = _infer_arrow_param(pname, node.get("body"), ctx)
        # Bind inferred param surface types so the body renders against them.
        saved = dict(ctx.var_types)
        for pname, ptype in zip(names, declared):
            if ptype is not None:
                ctx.var_types[pname] = ptype
        params = ", ".join(
            f"{_v3_ident(p, 'arrow parameter')} {_go_v3_type(t, ctx.types) or 'any'}"
            for p, t in zip(names, declared)
        )
        body = _go_v3_expr(node.get("body"), ctx)
        body_t = _go_v3_type(_go_v3_infer_type(node.get("body"), ctx), ctx.types)
        ctx.var_types = saved
        ret = f" {body_t}" if body_t else ""
        rendered = f"func({params}){ret} {{ return {body} }}"
        # By-value capture (docs/closures.md, syntax-2.0 §3.5). An arrow
        # snapshots the mutable names it READS at arrow-creation time, and the
        # front end owns which names those are: the node carries `captures`
        # (`src/revl/lower.py::_mutable_free_vars`), so no backend re-derives
        # them. A Go closure captures the enclosing VARIABLE rather than its
        # value, so without a pin this tier answered the value the `var` held
        # WHEN THE ARROW RAN — `var n = 1  let f = (x: Int) => x + n  n = 100
        # return f(5)` gave 105 where every other tier gives 6, a plausible
        # wrong number against an explicitly decided guarantee.
        #
        # `n := n` inside an enclosing scope is Go's own by-value snapshot, the
        # idiom `_emit_pins` already uses for a derived inverse. It is spelled
        # here as an IIFE AROUND the arrow rather than a statement before it,
        # for two reasons: an arrow is an EXPRESSION (there is no statement
        # position to pin in — `let f = (…) => …` is only one of the places one
        # appears), and a shadow emitted at statement level would cover the
        # rest of the enclosing body and swallow the very reassignment the
        # snapshot exists to be immune to. The wrapper runs where the literal
        # appears, so the copy is taken at CREATION time and not per call.
        # `_ = n` follows each pin because a capture the rendered body reaches
        # only through a nested arrow would otherwise be an unused variable,
        # which is a compile error on this tier rather than a warning.
        captures = node.get("captures") or []
        if captures:
            sig = ", ".join(_go_v3_type(t, ctx.types) or "any" for t in declared)
            pins = " ".join(
                f"{local} := {local}; _ = {local};"
                for local in (_v3_ident(c, "capture") for c in captures))
            return f"func() func({sig}){ret} {{ {pins} return {rendered} }}()"
        return rendered

    if kind == "if":
        exp_t = _go_v3_type(expected, ctx.types) if expected else _go_v3_type(
            _go_v3_infer_type(node.get("then"), ctx), ctx.types)
        exp_t = exp_t or "any"
        cond = _go_v3_expr(node.get("cond"), ctx)
        then = _go_v3_expr(node.get("then"), ctx, expected)
        els = _go_v3_expr(node.get("else"), ctx, expected)
        return f"func() {exp_t} {{ if {cond} {{ return {then} }}; return {els} }}()"

    if kind == "builtin":
        scanned = _go_v3_scan_read(node, ctx)
        if scanned is not None:
            return scanned
        target_node = node.get("target")
        target = _go_v3_expr(target_node, ctx)
        if target_node.get("kind") not in _V3_GO_ATOMIC:
            target = f"({target})"
        # `xs.push({..})` hands the element to `xs`'s declared element type,
        # which names a record literal two records share the fields of
        arg_expected = _v3_push_elem(
            node, lambda n: _go_v3_infer_type(n, ctx), ctx.types)
        args = [_go_v3_expr(a, ctx, arg_expected) for a in node.get("args") or []]
        return _go_v3_builtin(ctx, node.get("method"), target_node, target, args)

    if kind == "interp":
        return _go_v3_interp(node, ctx)

    if kind == "match":
        return _go_v3_match(node, ctx, expected)

    if kind == "optfield":
        return _go_v3_optchain(node, ctx, field=node.get("name"))

    if kind == "optcall":
        return _go_v3_optchain(node, ctx, method=node.get("method"),
                               args=node.get("args") or [])

    raise EmitError(f"unsupported v3 expression kind {kind!r} in Go backend")


def _infer_arrow_param(name, body, ctx):
    """Recover an untyped lambda parameter's surface type from its first use in
    the body (the other side of a binary op, an index/builtin receiver)."""
    found = []

    def walk(node):
        if found or not isinstance(node, dict):
            return
        if node.get("kind") == "bin":
            for a, b in ((node.get("left"), node.get("right")),
                         (node.get("right"), node.get("left"))):
                if isinstance(a, dict) and a.get("kind") in ("var", "name") \
                        and (a.get("name") or a.get("id")) == name:
                    other = _go_v3_infer_type(b, ctx)
                    if other:
                        found.append(other)
                        return
        for v in node.values():
            if isinstance(v, (dict, list)):
                walk(v)

    def walk_any(node):
        if isinstance(node, list):
            for x in node:
                walk_any(x)
        elif isinstance(node, dict):
            walk(node)
            for v in node.values():
                walk_any(v)

    walk_any(body)
    return found[0] if found else None


def _v3_push_elem(node, infer, types):
    """The element type of `xs` in `xs.push(x)` when it is a declared record,
    else None: the target a record-literal argument is built for. `infer`
    types the receiver, `types` is the document's declared types."""
    if node.get("method") != "push" or len(node.get("args") or []) != 1:
        return None
    recv = infer(node.get("target"))
    if not (isinstance(recv, str) and recv.startswith("List[")
            and recv.endswith("]")):
        return None
    elem = recv[5:-1]
    return elem if (types.get(elem) or {}).get("kind") == "record" else None


def _go_v3_builtin(ctx, method, target_node, target, args):
    ctx.used_stdlib = True
    rt = _go_v3_infer_type(target_node, ctx)
    is_str = (rt == "Str")
    if method == "length":
        return f"revlStrLen({target})" if is_str else f"revlListLen({target})"
    if method == "push":
        return f"revlListPush({target}, {args[0]})"
    if method == "concat":
        return (f"revlStrConcat({target}, {args[0]})" if is_str
                else f"revlListConcat({target}, {args[0]})")
    if method == "slice":
        return (f"revlStrSlice({target}, {args[0]}, {args[1]})" if is_str
                else f"revlListSlice({target}, {args[0]}, {args[1]})")
    if method == "indexOf":
        if is_str:
            return f"revlStrIndexOf({target}, {args[0]})"
        # revl has ONE equality and it is STRUCTURAL (syntax-2.0 §3.4). Go `==`
        # is field-wise for a comparable element and a COMPILE ERROR for one
        # that is not — a slice, or a struct holding one — so
        # `revlListIndexOf[T comparable]` could not be instantiated at all for a
        # `List[List[T]]`: `[[1], [2, 3]].indexOf([2, 3])` type-checked in the
        # frontend, emitted cleanly, and would not build. The same split the
        # `==` arm already makes above: a scalar element keeps the native
        # operator, everything else goes through `revlEq` (reflect.DeepEqual),
        # which is field-wise and element-wise all the way down and therefore
        # the same relation for the elements `==` could also have compared.
        elem = (rt[5:-1].strip()
                if isinstance(rt, str) and rt.startswith("List[") and rt.endswith("]")
                else None)
        if elem in _GO_SCALARS:
            return f"revlListIndexOf({target}, {args[0]})"
        ctx.needs_reflect = True
        return f"revlListIndexOfEq({target}, {args[0]})"
    if method == "split":
        return f"revlStrSplit({target}, {args[0]})"
    if method == "join":
        return f"revlJoin({target}, {args[0]})"
    if method == "repeat":
        return f"revlStrRepeat({target}, {args[0]})"
    if method == "charAt":
        return f"revlStrCharAt({target}, {args[0]})"
    if method == "charCodeAt":
        return f"revlStrCharCodeAt({target}, {args[0]})"
    # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
    # the Unicode scalar at code-point index i, via the same rune-indexed
    # helper as charCodeAt.
    if method == "codepoint_at":
        return f"revlStrCharCodeAt({target}, {args[0]})"
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char), the same closure as the component tier.
    if method == "to_char":
        return f"{_GO_TO_CHAR}({target})"
    if method in _GO_CHAR_CLASS:
        return _go_char_class(method, target)
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith):
    # HasPrefix/HasSuffix compare bytes, and a code-point prefix of a UTF-8
    # string is exactly a byte prefix.
    if method == "startsWith":
        return f"{ctx.strings_alias}.HasPrefix({target}, {args[0]})"
    if method == "endsWith":
        return f"{ctx.strings_alias}.HasSuffix({target}, {args[0]})"
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): strconv.FormatInt
    # base 10 is exact decimal for an int64, and unlike fmt.Sprintf("%d", x) it
    # takes the int64 directly instead of boxing it into an `any` (item 434
    # (f): 2 allocs/16 B -> 1 alloc/4 B). Int32 widens first; FormatInt's
    # parameter is int64.
    if method == "to_str":
        if rt == "Float":
            # A Float renders through revlFtoa, the canonical ECMAScript
            # Number::toString a `${aFloat}` interpolation uses on this tier —
            # so `x.to_str()` and `${x}` agree byte-for-byte (review item 12).
            ctx.needs_ftoa = True
            return f"revlFtoa({target})"
        ctx.needs_strconv = True
        if rt == "Int32":
            return f"strconv.FormatInt(int64({target}), 10)"
        return f"strconv.FormatInt({target}, 10)"
    # The Map value type (docs/stdlib-2.0.md §Map): persistent Go maps —
    # `set` copies into a fresh map, `lookup` answers the sealed RevlOpt.
    if method == "set":
        return f"revlMapSet({target}, {args[0]}, {args[1]})"
    if method == "lookup":
        return f"revlMapGet({target}, {args[0]})"
    if method == "has":
        return f"revlMapHas({target}, {args[0]})"
    # The iteration/remove step (docs/stdlib-2.0.md §Map): the same helpers
    # as the component tier, in _V3_MAP_PREAMBLE.
    if method == "size":
        return f"int64(len({target}))"
    if method == "keys":
        return f"revlMapKeys({target})"
    if method == "remove":
        return f"revlMapRemove({target}, {args[0]})"
    # Integer division and modulo (docs/arithmetic.md). Go `/` truncates and
    # `%` takes the dividend's sign, which is what revl specifies, so
    # div_trunc is native; the other three are helpers so every tier computes
    # the same thing.
    # Int/Int32 width conversions (docs/arithmetic.md). Widening Int32 -> Int
    # is a plain int64 conversion; narrowing Int -> Int32 re-imposes the 32-bit
    # bound through revlToI32, which panics out of range. `to_int` is ALSO the
    # Str parse (FR-9, docs/stdlib-2.0.md §Str.to_int): revlParseInt answers
    # the tier's sealed RevlOpt — None for empty/partial/`+` spellings and for
    # out-of-i64-range values, which strconv-style overflow would otherwise
    # have to throw for.
    if method == "to_int":
        if rt == "Str":
            ctx.needs_parse_int = True
            return f"revlParseInt({target})"
        return f"int64({target})"
    if method == "to_int32":
        ctx.needs_overflow32 = True
        return f"revlToI32({target})"
    if method == "div_trunc":
        ctx.needs_int_arith = True
        return f"revlDivTrunc({target}, {args[0]})"
    if method in ("div_floor", "div_euclid", "mod"):
        ctx.needs_int_arith = True
        helper = {"div_floor": "revlDivFloor", "div_euclid": "revlDivEuclid",
                  "mod": "revlMod"}[method]
        return f"{helper}({target}, {args[0]})"
    # The total arithmetic forms (docs/arithmetic.md): the overflow tests the
    # trapping `revlAdd/revlSub/revlMul` helpers use, with the fault carried
    # out as an Err arm instead of a panic. An immediately-applied func
    # literal evaluates each operand exactly once; the Ok/Err arms are the
    # two-value RevlResult struct (item 434 (d)).
    if method in _GO_CHECKED_ARITH:
        if method == "checked_add":
            body = ("_r := _a + _b; "
                    "if (_a > 0 && _b > 0 && _r < 0) || "
                    "(_a < 0 && _b < 0 && _r >= 0) { "
                    'return RevlResult[int64, string]{ErrV: "revl: Int overflow"} }; '
                    "return RevlResult[int64, string]{OkV: _r, Ok: true}")
        elif method == "checked_sub":
            body = ("_r := _a - _b; "
                    "if (_b < 0 && _r < _a) || (_b > 0 && _r > _a) { "
                    'return RevlResult[int64, string]{ErrV: "revl: Int overflow"} }; '
                    "return RevlResult[int64, string]{OkV: _r, Ok: true}")
        else:
            body = ('if _a == 0 || _b == 0 { '
                    "return RevlResult[int64, string]{OkV: 0, Ok: true} }; "
                    "if (_a == (-9223372036854775807 - 1) && _b == -1) || "
                    "(_a == -1 && _b == (-9223372036854775807 - 1)) { "
                    'return RevlResult[int64, string]{ErrV: "revl: Int overflow"} }; '
                    "_r := _a * _b; "
                    "if _r/_b != _a { "
                    'return RevlResult[int64, string]{ErrV: "revl: Int overflow"} }; '
                    "return RevlResult[int64, string]{OkV: _r, Ok: true}")
        return (f'func(_a, _b int64) RevlResult[int64, string] {{ {body} }}'
                f'({target}, {args[0]})')
    # The total division forms (docs/arithmetic.md): same quotient as the
    # faulting operation, but a zero divisor yields Err(reason) instead of
    # panicking — `fail` is refused in a pure fn, so the error travels as a
    # value. An immediately-applied func literal evaluates each operand
    # exactly once; the Ok/Err arms are the two-value RevlResult struct
    # (item 434 (d)).
    if method in _GO_CHECKED_DIV:
        if method != "checked_div_trunc":
            ctx.needs_int_arith = True
        quotient = {"checked_div_trunc": "_a / _b",
                    "checked_div_floor": "revlDivFloor(_a, _b)",
                    "checked_div_euclid": "revlDivEuclid(_a, _b)",
                    "checked_mod": "revlMod(_a, _b)"}[method]
        overflow_err = "" if method == "checked_mod" else (
            'if _a == (-9223372036854775807 - 1) && _b == -1 { '
            'return RevlResult[int64, string]{ErrV: "revl: Int overflow"} }; ')
        return (f'func(_a, _b int64) RevlResult[int64, string] {{ '
                f'if _b == 0 {{ return RevlResult[int64, string]'
                f'{{ErrV: "{_GO_DIV_ZERO_MSG}"}} }}; '
                f'{overflow_err}'
                f'return RevlResult[int64, string]{{OkV: {quotient}, Ok: true}} }}'
                f'({target}, {args[0]})')
    raise EmitError(f"unknown v3 builtin method {method!r}")


def _go_v3_interp(node: dict, ctx: _V3GoCtx) -> str:
    """`${..}` interpolation, rendered from the operand types the emitter knows.

    `fmt.Sprintf` with `%v` takes `...any`, so every operand is boxed into an
    interface: `${a}/${b}` over two `Str` measured 3 allocs / 48 B where the
    same emitter's `a + "/" + b` measured 1 / 16 (roadmap item 434 (f)). Where
    every part's type is known, each renders to a `string`-typed piece and the
    whole interpolation is a `+` chain: one allocation for the result, no
    boxing, and no `fmt` import at all. `%v` stays only as the fallback for a
    part whose type could not be inferred.
    """
    # Every part is rendered exactly once; both spellings are built in the same
    # pass so the fallback is a choice at the end rather than a second walk
    # (rendering twice would double any ctx feature flag a part sets).
    pieces: list[str] = []
    fmt_parts: list[str] = []
    args: list[str] = []
    typed = True
    wants_strconv = False
    for part_kind, value in node.get("parts") or []:
        if part_kind == "text":
            text = str(value)
            pieces.append(_go_string(text))
            fmt_parts.append(text.replace("%", "%%"))
            continue
        vt = _go_v3_infer_type(value, ctx)
        rendered = _go_v3_expr(value, ctx)
        if vt == "Float":
            # A `Float` renders through the canonical ECMAScript form, not
            # Go's `%v` (`%v` matches for these values but diverges elsewhere,
            # e.g. `1e-07` vs `1e-7`); see docs/strings.md. revlFtoa already
            # answers a string, so it is the piece on both paths.
            ctx.needs_ftoa = True
            pieces.append(f"revlFtoa({rendered})")
            fmt_parts.append("%s")
            args.append(f"revlFtoa({rendered})")
            continue
        fmt_parts.append("%v")
        args.append(rendered)
        if vt == "Str":
            pieces.append(rendered)
        elif vt in ("Int", "Int32"):
            # strconv.FormatInt renders the same decimal `%v`/`%d` does for an
            # integer, from the int64 itself rather than through an `any`.
            wants_strconv = True
            inner = rendered if vt == "Int" else f"int64({rendered})"
            pieces.append(f"strconv.FormatInt({inner}, 10)")
        elif vt == "Bool":
            # `%v` on a bool is "true"/"false", which is FormatBool exactly.
            wants_strconv = True
            pieces.append(f"strconv.FormatBool({rendered})")
        else:
            typed = False
    if not args:
        return _go_string("".join(fmt_parts))
    if typed:
        if wants_strconv:
            ctx.needs_strconv = True
        # A lone piece is already a `string`; `+` needs at least two operands.
        if len(pieces) == 1:
            return pieces[0]
        return "(" + " + ".join(pieces) + ")"
    ctx.needs_fmt = True
    return f"fmt.Sprintf({_go_string(''.join(fmt_parts))}, {', '.join(args)})"


def _go_v3_optchain(node, ctx: _V3GoCtx, *, field=None, method=None, args=None):
    """`?.field` / `?.method(..)` -> revlOptMap over the Opt payload."""
    ctx.used_stdlib = True
    target_node = node.get("target")
    target = _go_v3_expr(target_node, ctx)
    tt = _go_v3_infer_type(target_node, ctx)
    if not (isinstance(tt, str) and tt.startswith("Opt[") and tt.endswith("]")):
        raise EmitError(
            f"optional chaining requires an Opt[..] receiver, got {tt!r}"
        )
    payload = tt[4:-1]
    go_payload = _go_v3_type(payload, ctx.types)
    # infer the closure's return type so Go can infer revlOptMap's B.
    if field is not None:
        spec = ctx.types.get(payload)
        ret_surface = None
        if spec and spec.get("kind") == "record":
            ret_surface = (spec.get("fields") or {}).get(field)
        body = f"_x.{_v3_field_ident(field)}"
    else:
        arg_renders = [_go_v3_expr(a, ctx) for a in args or []]
        # optcall receiver payload becomes _x; render the builtin against it.
        # `_go_v3_builtin` dispatches several rows on the RECEIVER's surface
        # type (`length` -> revlStrLen vs revlListLen, `concat`, `slice`,
        # `indexOf`, `to_str` -> revlFtoa vs FormatInt), and the synthetic
        # `__optx` node carried none: an `Opt[Str]?.length()` picked the List
        # helper and the emitted package did not build
        # ("type string of _x does not match []T"). The payload type is right
        # here, so bind it for the length of the render.
        ret_surface = _v3_builtin_ret_type(method, payload)
        # `__optx` is synthetic and written here only: the arguments above and
        # the receiver are already rendered, so no other chain can be mid-render
        # and there is nothing to save or restore.
        ctx.var_types["__optx"] = payload
        body = _go_v3_builtin(
            ctx, method, {"kind": "var", "name": "__optx"}, "_x", arg_renders
        )
    go_ret = _go_v3_type(ret_surface, ctx.types) if ret_surface else "any"
    return (f"revlOptMap({target}, func(_x {go_payload}) {go_ret} "
            f"{{ return {body} }})")


def _go_v3_match_opt(node, ctx: _V3GoCtx, expected, scrut_node, opt_inner,
                     exp_t) -> str:
    """A `match` over an Opt scrutinee on the two-value struct (item 434 (d)).

    Opt is `struct { Value T; Ok bool }`, so the match discriminates on `.Ok`
    in an if/else instead of a type switch — the go mirror of the component
    tier's `(T, bool)` tuple match. A `Some` arm binds `_m.Value`; a `None`
    arm has no payload; a wildcard `_` binds the whole Opt and covers whichever
    arm is absent."""
    arms = node.get("arms") or []
    some_arm = next((a for a in arms if a.get("pattern") == "Some"), None)
    none_arm = next((a for a in arms if a.get("pattern") == "None"), None)
    wild = next((a for a in arms if a.get("pattern") == "_"), None)
    st = f"Opt[{opt_inner}]"
    scrutinee = _go_v3_expr(scrut_node, ctx)
    lines = [f"func() {exp_t} {{"]
    lines.append(f"\t_m := {scrutinee}")

    # A wildcard is the ONLY arm: no discrimination, evaluate its body once.
    if some_arm is None and none_arm is None and wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t{gobind} := _m")
            lines.append(f"\t_ = {gobind}")
        else:
            lines.append("\t_ = _m")
        lines.append(f"\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
        lines.append("}()")
        return "\n".join(lines)

    # The present (Some) side.
    lines.append("\tif _m.Ok {")
    if some_arm is not None:
        bind = some_arm.get("bind")
        if bind and bind != "_":
            ctx.var_types[bind] = opt_inner
            gobind = _v3_ident(bind, "match bind")
            lines.append(f"\t\t{gobind} := _m.Value")
            lines.append(f"\t\t_ = {gobind}")
        else:
            lines.append("\t\t_ = _m.Value")
        lines.append(f"\t\treturn {_go_v3_expr(some_arm.get('body'), ctx, expected)}")
    elif wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t\t{gobind} := _m")
            lines.append(f"\t\t_ = {gobind}")
        else:
            lines.append("\t\t_ = _m")
        lines.append(f"\t\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
    else:
        lines.append('\t\tpanic("unreachable: non-exhaustive match")')
    lines.append("\t}")

    # The absent (None) side.
    if none_arm is not None:
        lines.append(f"\treturn {_go_v3_expr(none_arm.get('body'), ctx, expected)}")
    elif wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t{gobind} := _m")
            lines.append(f"\t_ = {gobind}")
        else:
            lines.append("\t_ = _m")
        lines.append(f"\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
    else:
        lines.append('\tpanic("unreachable: non-exhaustive match")')
    lines.append("}()")
    return "\n".join(lines)


def _go_v3_match_result(node, ctx: _V3GoCtx, expected, scrut_node,
                        res_ok, res_err, exp_t) -> str:
    """A `match` over a Result scrutinee on the two-value struct (item 434 (d)).

    Result is `struct { OkV T; ErrV E; Ok bool }`, so the match discriminates
    on `.Ok` in an if/else instead of a type switch — the same shape as the Opt
    match above. An `Ok` arm binds `_m.OkV`, an `Err` arm binds `_m.ErrV`, and a
    wildcard `_` binds the whole Result and covers whichever arm is absent. A
    composite-literal scrutinee (`match Ok(1) { .. }`, item 313) needs no
    interface-typed temp here: `.Ok`/`.OkV`/`.ErrV` read straight off the value."""
    arms = node.get("arms") or []
    ok_arm = next((a for a in arms if a.get("pattern") == "Ok"), None)
    err_arm = next((a for a in arms if a.get("pattern") == "Err"), None)
    wild = next((a for a in arms if a.get("pattern") == "_"), None)
    st = f"Result[{res_ok}, {res_err}]"
    scrutinee = _go_v3_expr(scrut_node, ctx)
    lines = [f"func() {exp_t} {{"]
    lines.append(f"\t_m := {scrutinee}")

    # A wildcard is the ONLY arm: no discrimination, evaluate its body once.
    if ok_arm is None and err_arm is None and wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t{gobind} := _m")
            lines.append(f"\t_ = {gobind}")
        else:
            lines.append("\t_ = _m")
        lines.append(f"\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
        lines.append("}()")
        return "\n".join(lines)

    # The Ok side.
    lines.append("\tif _m.Ok {")
    if ok_arm is not None:
        bind = ok_arm.get("bind")
        if bind and bind != "_":
            ctx.var_types[bind] = res_ok
            gobind = _v3_ident(bind, "match bind")
            lines.append(f"\t\t{gobind} := _m.OkV")
            lines.append(f"\t\t_ = {gobind}")
        else:
            lines.append("\t\t_ = _m.OkV")
        lines.append(f"\t\treturn {_go_v3_expr(ok_arm.get('body'), ctx, expected)}")
    elif wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t\t{gobind} := _m")
            lines.append(f"\t\t_ = {gobind}")
        else:
            lines.append("\t\t_ = _m")
        lines.append(f"\t\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
    else:
        lines.append('\t\tpanic("unreachable: non-exhaustive match")')
    lines.append("\t}")

    # The Err side.
    if err_arm is not None:
        bind = err_arm.get("bind")
        if bind and bind != "_":
            ctx.var_types[bind] = res_err
            gobind = _v3_ident(bind, "match bind")
            lines.append(f"\t{gobind} := _m.ErrV")
            lines.append(f"\t_ = {gobind}")
        else:
            lines.append("\t_ = _m.ErrV")
        lines.append(f"\treturn {_go_v3_expr(err_arm.get('body'), ctx, expected)}")
    elif wild is not None:
        wbind = wild.get("bind")
        if wbind and wbind != "_":
            ctx.var_types[wbind] = st
            gobind = _v3_ident(wbind, "match bind")
            lines.append(f"\t{gobind} := _m")
            lines.append(f"\t_ = {gobind}")
        else:
            lines.append("\t_ = _m")
        lines.append(f"\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
    else:
        lines.append('\tpanic("unreachable: non-exhaustive match")')
    lines.append("}()")
    return "\n".join(lines)


def _v3_infer_arm_body(arm, scrut_t, ctx: _V3GoCtx):
    """The surface type of a match arm's body with the arm's binder in scope.

    A binder shadows any outer binding of its name, so it is typed as the
    arm's payload (the whole scrutinee for a wildcard) and, when that is
    unknown, as nothing, never as the outer binding (issue #3075)."""
    bind = arm.get("bind")
    if not bind or bind == "_":
        return _go_v3_infer_type(arm.get("body"), ctx)
    bound = scrut_t if arm.get("pattern") == "_" else arm.get("payload_type")
    outer = ctx.var_types
    ctx.var_types = {k: v for k, v in outer.items() if k != bind}
    if bound is not None:
        ctx.var_types[bind] = bound
    try:
        return _go_v3_infer_type(arm.get("body"), ctx)
    finally:
        ctx.var_types = outer


def _go_v3_match(node: dict, ctx: _V3GoCtx, expected) -> str:
    scrut_node = node.get("scrutinee")
    scrutinee = _go_v3_expr(scrut_node, ctx)
    st = _go_v3_infer_type(scrut_node, ctx)
    arms = node.get("arms") or []
    exp_t = _go_v3_type(expected, ctx.types) if expected else None
    if not exp_t:
        for arm in arms:
            exp_t = _go_v3_type(_v3_infer_arm_body(arm, st, ctx), ctx.types)
            if exp_t:
                break
    exp_t = exp_t or "any"

    # A scrutinee whose Go type is concrete (a scalar, record, list, or a
    # narrowed Opt/variant case struct) cannot back a type-switch — `x.(type)`
    # is a compile error on a non-interface. The only pattern that can match a
    # concrete value here is the wildcard, so lower to its body directly rather
    # than to a switch (item 280).
    if st is not None and not _go_v3_is_interface(st, ctx.types):
        wild = next((a for a in arms if a.get("pattern") == "_"), None)
        if wild is not None:
            lines = [f"func() {exp_t} {{"]
            wbind = wild.get("bind")
            # `wbind == "_"` has no name to hold the value; discard it the
            # same way an unbound arm does (Go: "cannot use _ as value").
            if wbind and wbind != "_":
                ctx.var_types[wbind] = st
                lines.append(f"\t{_v3_ident(wbind, 'match bind')} := {scrutinee}")
                lines.append(f"\t_ = {_v3_ident(wbind, 'match bind')}")
            else:
                lines.append(f"\t_ = {scrutinee}")
            lines.append(f"\treturn {_go_v3_expr(wild.get('body'), ctx, expected)}")
            lines.append("}()")
            return "\n".join(lines)

    # classify the scrutinee's ADT family
    is_opt = isinstance(st, str) and st.startswith("Opt[") and st.endswith("]")
    is_result = isinstance(st, str) and st.startswith("Result[") and st.endswith("]")
    opt_inner = st[4:-1] if is_opt else None
    res_ok = res_err = None
    if is_result:
        res_ok, res_err = _v3_split_generic(st[7:-1])

    if is_opt:
        # item 434 (d): Opt is a two-value struct, not a sealed interface, so
        # the match discriminates on `.Ok` in an if/else rather than a type
        # switch (the (T, bool) shape the component tier's tuple match uses).
        return _go_v3_match_opt(node, ctx, expected, scrut_node, opt_inner, exp_t)

    if is_result:
        # item 434 (d): Result is likewise a two-value struct now, so it
        # discriminates on `.Ok` in an if/else (Ok payload `.OkV`, Err payload
        # `.ErrV`) rather than the sealed-interface type switch below.
        return _go_v3_match_result(node, ctx, expected, scrut_node,
                                   res_ok, res_err, exp_t)

    lines = [f"func() {exp_t} {{"]
    # item 313: a scrutinee that is not a bare identifier — a user-variant
    # CONSTRUCTOR LITERAL such as `match SomeVariant(1) { .. }` — renders to a
    # composite literal placed straight into the type-switch init clause, which
    # is invalid Go twice over: the `{` of the composite is read as the switch
    # body (`expected '}', found ..`), and `.(type)` requires an interface but
    # the composite is a concrete case struct. Bind it to an interface-typed
    # temp first so the switch both parses and can discriminate; an identifier
    # scrutinee keeps the inline form byte-for-byte (a variable is already
    # interface-typed). (Opt and Result returned early as two-value structs.)
    scrut_kind = scrut_node.get("kind") if isinstance(scrut_node, dict) else None
    if scrut_kind in ("var", "name"):
        switch_operand = scrutinee
    else:
        iface_t = (_go_v3_type(st, ctx.types) if st else "") or "any"
        lines.append(f"\tvar _s {iface_t} = {scrutinee}")
        switch_operand = "_s"
    lines.append(f"\tswitch _m := {switch_operand}.(type) {{")
    has_wild = False
    for arm in arms:
        pattern = arm.get("pattern")
        bind = arm.get("bind")
        if pattern == "_":
            has_wild = True
            lines.append("\tdefault:")
            lines.append("\t\t_ = _m")
            body = _go_v3_expr(arm.get("body"), ctx, expected)
            lines.append(f"\t\treturn {body}")
            continue
        # determine the case struct type and the bound payload's surface type.
        # Opt and Result returned early as two-value structs; only a declared
        # user variant reaches this sealed-interface type switch.
        adt = st if isinstance(st, str) else ctx.case_adt.get(pattern)
        if adt is None:
            raise EmitError(f"cannot resolve match case {pattern!r}")
        payload_surface = ctx.case_payload.get(pattern)
        generic = _v3_generic_variant(adt, ctx.types)
        if generic is not None:
            # issue #2471: the case struct of an applied generic variant is
            # instantiated like the scrutinee (`MbJj[int64]` under `Mb[Int]`),
            # and the bound payload takes the substituted type
            head, params, args = generic
            instance = f"{head}[{', '.join(args)}]"
            case_type = (f"{_v3_ident(head, 'type name')}{pattern}"
                         f"{_go_v3_type_args(instance, ctx.types)}")
            payload_surface = _v3_subst(payload_surface, dict(zip(params, args)))
        else:
            case_type = f"{_v3_ident(adt, 'type name')}{pattern}"
        lines.append(f"\tcase {case_type}:")
        # `bind == "_"` (`Case(_) => ..`) has no name to hold the value;
        # discard it the same way an unbound arm does, rather than declaring
        # and reading back a literal `_` (Go: "cannot use _ as value").
        if bind and bind != "_":
            ctx.var_types[bind] = payload_surface
            gobind = _v3_ident(bind, "match bind")
            lines.append(f"\t\t{gobind} := _m.Value")
            # A payload bound but never read in the arm body is a Go
            # `declared and not used` build error; pin it so an unused
            # payload compiles, mirroring the wildcard path above (item 304).
            lines.append(f"\t\t_ = {gobind}")
        else:
            lines.append("\t\t_ = _m")
        body = _go_v3_expr(arm.get("body"), ctx, expected)
        lines.append(f"\t\treturn {body}")
    if not has_wild:
        lines.append("\tdefault:")
        lines.append("\t\t_ = _m")
        lines.append('\t\tpanic("unreachable: non-exhaustive match")')
    lines.append("\t}")
    lines.append("}()")
    return "\n".join(lines)


# item 379 (docs/design/379-break-continue.md): the frame-neutrality invariant is
# enforced whole-IR in the frontend; this is the cheap per-emitter guard.
_LOOP_REGISTERING_STEPS = frozenset({
    "effect", "let-effect", "emit", "timer", "approval", "spawn",
})


def _guard_frame_neutral_loop(body) -> None:
    for child in body or []:
        if isinstance(child, dict) and child.get("step") in _LOOP_REGISTERING_STEPS:
            raise EmitError(
                f"frame-neutral loop invariant: a `{child['step']}` step inside a "
                "while/for body (docs/design/379-break-continue.md)")


# ---------------------------------------------------------------------------
# The self-rebind (unique-ownership) lowering, roadmap item 434 (a) and (b),
# on item 445's frontend marker.
#
# `out = out.push(x)` and `m = m.set(k, v)` lower through revlListPush /
# revlMapSet, which COPY: the correct lowering for a persistent value, and a
# quadratic for the loop idiom, where the previous value is dead the instant
# the assignment lands. Measured, building a 1000-element list: 1001 allocs /
# 4,274,103 B against a hand-written `append`'s 1 / 8,192; 1000 map insertions:
# 3989 / 19,168,881 against an in-place `m[k] = v`'s 5 / 54,609.
#
# A destructive lowering is only sound where nothing else can observe the write,
# so the rewrite is gated on a proof that the value is UNIQUELY OWNED by the
# binding rather than on a special case for the assignment. THAT PROOF NO LONGER
# LIVES HERE. It is an aliasing question about the source and not about Go, item
# 436 had answered the same question independently for the python tier, and item
# 445 lifted the single answer into the frontend (`src/revl/ownership.py`) —
# where it is also flow-sensitive, so a local that escapes at one point and is
# reborn from a fresh literal before the next write is owned at that write.
#
# What arrives is `"unique": True` on the `assign` step: the binding owns its
# object outright at this write, so the copy revlListPush makes is unobservable
# and `append` is the faithful lowering. Absence means "not proven", which is
# always the persistent helper.
#
# `"unique": "copy"` is DELIBERATELY NOT HONOURED here. It marks a local born
# off another name (`var out = m`), owned only if the tier materialises a
# defensive copy at that birth; the python tier does (`out = dict(m)`), this one
# does not, and ignoring the marker keeps the copying helper, which is correct.
# Nothing is `Str`: a Go string cannot be mutated, which is what (e)'s
# strings.Builder below exists for.


# the persistent methods with a destructive Go statement.
_V3_LINEAR_WRITE_METHODS = {"push": "List", "set": "Map", "remove": "Map"}


def _v3_walk_nodes(node):
    """Every dict reachable from `node`: statements and expressions alike."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _v3_walk_nodes(value)
    elif isinstance(node, list):
        for value in node:
            yield from _v3_walk_nodes(value)


# ---------------------------------------------------------------------------
# The string-accumulator lowering, roadmap item 434 (e).
#
# `out = out + x + sep` in a loop lowers verbatim, so building n pieces
# allocates n whole intermediate strings: 1001 allocs / 3,717,392 B at n=1000
# against a strings.Builder's 1 / 8,192. A Go string cannot be mutated, so
# unlike (a)/(b) there is no destructive form; the accumulation has to move
# into a Builder that spans the loop.
#
# The rewrite applies to a loop only when, over the WHOLE loop (its condition
# or iterable included), every assignment to the accumulator is a `+`/`concat`
# chain whose leftmost operand is the accumulator itself, the accumulator
# appears nowhere else, and the loop body contains no `return`. Those three
# together mean no one can observe the accumulator between the loop's first
# and last write, which is exactly what lets the value live in the Builder for
# the loop's extent and be materialized once, after it.


def _v3_str_concat_pieces(value, name: str):
    """`(root, [piece, ...])` for `name + p1 + p2 …`, else None.

    The chain is left-nested, so this walks the left spine down to what must be
    a read of `name` itself. `Int`/`Int32`/`Float` `+` is arithmetic, not
    concatenation, and never matches.
    """
    pieces: list = []
    node = value
    while isinstance(node, dict):
        kind = node.get("kind")
        if (kind == "bin" and node.get("op") == "+"
                and node.get("operands") not in ("Int", "Int32", "Float")):
            pieces.append(node.get("right"))
            node = node.get("left")
            continue
        if kind == "builtin" and node.get("method") == "concat":
            args = node.get("args") or []
            if len(args) != 1:
                return None
            pieces.append(args[0])
            node = node.get("target")
            continue
        break
    if not (pieces and isinstance(node, dict) and node.get("kind") == "var"
            and node.get("name") == name):
        return None
    pieces.reverse()
    return node, pieces


def _v3_str_accumulators(loop: dict, ctx: _V3GoCtx) -> list:
    """The `Str` locals this loop accumulates into and nothing else touches."""
    body = loop.get("body") or []
    if any(n.get("step") == "return" for n in _v3_walk_nodes(body)):
        # the accumulator is materialized after the loop, which a return skips
        return []
    permitted: set = set()
    found: list = []
    disqualified: set = set()
    for stmt in _v3_walk_nodes(body):
        if stmt.get("step") not in ("let", "assign"):
            continue
        name = stmt.get("name")
        parsed = (_v3_str_concat_pieces(stmt.get("value"), name)
                  if stmt.get("step") == "assign" else None)
        if parsed is None or ctx.var_types.get(name) != "Str":
            # a `let` re-declares the name inside the loop, and any other
            # assignment writes a value the Builder would not hold
            disqualified.add(name)
            continue
        if name not in found:
            found.append(name)
        permitted.add(id(parsed[0]))
    for node in _v3_walk_nodes(loop):
        if node.get("kind") == "var" and id(node) not in permitted:
            disqualified.add(node.get("name"))
    return [name for name in found
            if name not in disqualified and name not in ctx.str_builders]


# ---------------------------------------------------------------------------
# The code-point scan lowering, roadmap item 434 (c) stage two.
#
# Stage one made a single `s.charCodeAt(i)` allocation-free by walking with
# utf8.DecodeRuneInString instead of materializing `[]rune(s)`, but a read is
# still O(i), so `while (i < n) { … s.charCodeAt(i) … i += 1 }` stays quadratic
# in TIME: the harness measures the emitted 78-code-point scan at ~10 us and
# the 780-code-point one at ~850 us, an 86x cost for a 10x input, against a
# hand-written `for _, r := range s` that grows 10.5x.
#
# Go already has the linear form. A `while` loop qualifies for it when the
# shape makes the rewrite unconditionally equivalent:
#
#   * the condition is `i < s.length()`, either written inline or through a
#     local bound to it that nothing in the function ever reassigns — so the
#     loop runs exactly `utf8.RuneCountInString(s)` times, which is exactly
#     what `range s` yields;
#   * `i` is 0 on entry (every write to it before the loop is at the top level
#     of the enclosing block and the last one assigns the literal 0);
#   * the only write to `i` inside the loop is a trailing `i = i + 1` at the
#     top level of the body, and the body has no `continue` of its own, so `i`
#     tracks the rune position on every iteration and is correct after a
#     `break` and after the loop;
#   * `s` is never reassigned in the function;
#   * and at least one `s.charCodeAt(i)` / `charAt(i)` / `codepoint_at(i)` sits
#     in the body, so there is something to gain.
#
# The loop then becomes `for _, r := range s`, keeping its own body verbatim,
# increment included, and each qualifying read is answered from `r` instead of
# walking the string again. Reads at any other index keep the helper, so they
# stay correct.

_V3_SCAN_READS = {
    "charCodeAt": "int64({rune})",
    "codepoint_at": "int64({rune})",
    # `range` yields U+FFFD for an invalid byte and so does revlStrCharAt, so
    # `string(r)` is what the helper would have answered.
    "charAt": "string({rune})",
}


def _v3_stmt_blocks(node):
    """Every statement list reachable from `node`, outermost first."""
    if isinstance(node, list):
        if any(isinstance(x, dict) and "step" in x for x in node):
            yield node
        for value in node:
            yield from _v3_stmt_blocks(value)
    elif isinstance(node, dict):
        for value in node.values():
            yield from _v3_stmt_blocks(value)


def _v3_writes_to(name: str, node) -> list:
    """Every `let`/`assign` to `name` anywhere under `node`."""
    return [n for n in _v3_walk_nodes(node)
            if n.get("step") in ("let", "assign") and n.get("name") == name]


def _v3_is_lit(node, value) -> bool:
    return (isinstance(node, dict) and node.get("kind") == "lit"
            and node.get("value") == value and node.get("value") is not True
            and node.get("value") is not False)


def _v3_len_receiver(node) -> str | None:
    """The name `x` for a `x.length()` node, else None."""
    if not (isinstance(node, dict) and node.get("kind") == "builtin"
            and node.get("method") == "length" and not (node.get("args") or [])):
        return None
    target = node.get("target") or {}
    return target.get("name") if target.get("kind") == "var" else None


def _v3_own_continue(body) -> bool:
    """True if `body` contains a `continue` bound to its own loop."""
    for stmt in body or []:
        if not isinstance(stmt, dict):
            continue
        step = stmt.get("step")
        if step == "continue":
            return True
        if step in ("while", "for"):
            continue  # binds to the nested loop, not to this one
        for key in ("body", "then", "else"):
            if _v3_own_continue(stmt.get(key)):
                return True
    return False


def _v3_scan_shape(loop: dict, preceding: list, fn_body) -> tuple | None:
    """`(str name, index name)` if `loop` is a code-point scan, else None."""
    cond = loop.get("cond") or {}
    if cond.get("kind") != "bin" or cond.get("op") != "<":
        return None
    left = cond.get("left") or {}
    if left.get("kind") != "var":
        return None
    index = left.get("name")
    body = loop.get("body") or []

    # the bound: `s.length()` inline, or a local bound to it once and never
    # written again
    right = cond.get("right") or {}
    text = _v3_len_receiver(right)
    if text is None and right.get("kind") == "var":
        bound = right.get("name")
        writes = _v3_writes_to(bound, fn_body)
        if len(writes) != 1 or writes[0].get("step") != "let":
            return None
        text = _v3_len_receiver(writes[0].get("value"))
    if text is None or text == index:
        return None
    if _v3_writes_to(text, fn_body):
        return None

    # `index` is 0 on entry: every write before the loop is at this block's top
    # level, and the last of them assigns the literal 0
    top = [s for s in preceding
           if s.get("step") in ("let", "assign") and s.get("name") == index]
    if not top or len(top) != len(_v3_writes_to(index, preceding)):
        return None
    if not _v3_is_lit(top[-1].get("value"), 0):
        return None

    # the only write inside the loop is a trailing `index = index + 1`
    inner = _v3_writes_to(index, body)
    if len(inner) != 1 or inner[0] is not body[-1]:
        return None
    step_value = inner[0].get("value") or {}
    if not (step_value.get("kind") == "bin" and step_value.get("op") == "+"):
        return None
    step_left = step_value.get("left") or {}
    if not (step_left.get("kind") == "var" and step_left.get("name") == index):
        return None
    if not _v3_is_lit(step_value.get("right"), 1):
        return None
    if _v3_own_continue(body):
        return None

    # something to gain: at least one code-point read at this index
    for node in _v3_walk_nodes(body):
        if node.get("kind") != "builtin" or node.get("method") not in _V3_SCAN_READS:
            continue
        target = node.get("target") or {}
        args = node.get("args") or []
        if (target.get("kind") == "var" and target.get("name") == text
                and len(args) == 1 and isinstance(args[0], dict)
                and args[0].get("kind") == "var"
                and args[0].get("name") == index):
            return text, index
    return None


def _v3_scan_loops(fn_node: dict) -> dict:
    """`{id(while node): (str name, index name)}` for `fn_node`'s scan loops."""
    body = fn_node.get("body") or []
    found: dict = {}
    for block in _v3_stmt_blocks(body):
        for i, stmt in enumerate(block):
            if isinstance(stmt, dict) and stmt.get("step") == "while":
                shape = _v3_scan_shape(stmt, block[:i], body)
                if shape is not None:
                    found[id(stmt)] = shape
    return found


def _go_v3_scan_read(node: dict, ctx: _V3GoCtx) -> str | None:
    """The rune already in hand for `s.charCodeAt(i)` inside a scan loop."""
    if not ctx.scan_cursors:
        return None
    shape = _V3_SCAN_READS.get(node.get("method"))
    if shape is None:
        return None
    target = node.get("target") or {}
    args = node.get("args") or []
    if target.get("kind") != "var" or len(args) != 1:
        return None
    arg = args[0]
    if not (isinstance(arg, dict) and arg.get("kind") == "var"):
        return None
    rune = ctx.scan_cursors.get((target.get("name"), arg.get("name")))
    return None if rune is None else shape.format(rune=rune)


def _go_v3_open_builders(loop: dict, ctx: _V3GoCtx, out: list, pad: str) -> list:
    """Declare a strings.Builder per accumulator, seeded with its current value."""
    opened = []
    for name in _v3_str_accumulators(loop, ctx):
        ident = _v3_ident(name, "binding")
        builder = f"_revlSB{ctx.str_builder_seq}"
        while builder in ctx.reserved_idents:
            ctx.str_builder_seq += 1
            builder = f"_revlSB{ctx.str_builder_seq}"
        ctx.str_builder_seq += 1
        ctx.reserved_idents.add(builder)
        ctx.str_builders[name] = builder
        ctx.needs_strings = True
        out.append(f"{pad}var {builder} {ctx.strings_alias}.Builder")
        out.append(f"{pad}{builder}.WriteString({ident})")
        opened.append((name, ident, builder))
    return opened


def _go_v3_close_builders(opened: list, ctx: _V3GoCtx, out: list, pad: str) -> None:
    """Materialize each accumulator once, immediately after the loop."""
    for name, ident, builder in opened:
        out.append(f"{pad}{ident} = {builder}.String()")
        del ctx.str_builders[name]


def _go_v3_self_rebind(node: dict, ctx: _V3GoCtx, name: str):
    """The destructive Go statement for a qualifying self-rebind, else None.

    The frontend has already decided that the binding uniquely owns its value
    at THIS write (item 445), so the copy the persistent helper makes is
    unobservable and the in-place form is the faithful lowering. `"copy"` is not
    honoured: this tier does not materialise the birth copy it is conditional on.
    """
    raw = node.get("name")
    if node.get("unique") is not True:
        return None
    value = node.get("value")
    if not (isinstance(value, dict) and value.get("kind") == "builtin"):
        return None
    method = value.get("method")
    target = value.get("target") or {}
    if method not in _V3_LINEAR_WRITE_METHODS or target.get("name") != raw:
        return None
    arg_expected = _v3_push_elem(
        value, lambda n: _go_v3_infer_type(n, ctx), ctx.types)
    args = [_go_v3_expr(a, ctx, arg_expected) for a in value.get("args") or []]
    if method == "push":
        return f"{name} = append({name}, {args[0]})"
    if method == "set":
        return f"{name}[{args[0]}] = {args[1]}"
    return f"delete({name}, {args[0]})"


def _empty_list_class(name, body) -> set:
    """`name` and every untyped empty-list binding of `body` it is assigned
    to or from, directly or through a chain (`out = a`, `out =
    out.concat(a)`). Go assigns and appends only between identical slice
    types, so the whole class is declared one type (issue #2918)."""
    empties = {n.get("name") for n in _v3_walk_nodes(body)
               if n.get("step") in ("let", "var") and _is_empty_list(n.get("value"))
               and not _list_pin(n.get("value"))}
    edges = []
    for n in _v3_walk_nodes(body):
        if n.get("step") != "assign" or n.get("name") not in empties:
            continue
        other = _local_ref(n.get("value")) or _local_ref(_self_concat(n))
        if other in empties and other != n.get("name"):
            edges.append((n["name"], other))
    group, changed = {name}, True
    while changed:
        changed = False
        for a, b in edges:
            if (a in group) != (b in group):
                group |= {a, b}
                changed = True
    return group


def _only_sized_or_appended(names, body, appends: bool) -> bool:
    """Whether every read of a local in `names` in `body` is a `.length()`,
    a value assigned to another of `names` (`out = a`, `out = out.concat(a)`),
    or, with `appends`, the receiver of its own unique `name = name.push(x)`
    (lowered to `append`, which takes any element); and every write is one
    of those or another `[]`. Such bindings build whatever their one element
    type, so unhinted ones keep the slice main gave them (`[]any{}` on the
    pure tier, the tier's `List[Int]` slice in a provide method: `[]int64{}`
    on ir_version 3, `[]int{}` before). Any other write (`out = xs`) fixes a
    type that guess could contradict."""
    refs, allowed = set(), set()
    for node in _v3_walk_nodes(body):
        value = node.get("value")
        if (node.get("step") == "assign" and node.get("name") in names
                and not _is_empty_list(value)):
            name = node["name"]
            self_push = (appends and node.get("unique") is True
                         and isinstance(value, dict)
                         and value.get("kind") == "builtin"
                         and value.get("method") == "push"
                         and _local_ref(value.get("target")) == name)
            if self_push:
                allowed.add(id(value["target"]))
            elif _local_ref(value) in names:
                allowed.add(id(value))
            elif _local_ref(_self_concat(node)) in names:
                allowed |= {id(value["target"]), id(value["args"][0])}
            else:
                return False
        if _local_ref(node) in names:
            refs.add(id(node))
        if (node.get("kind") == "builtin" and node.get("method") == "length"
                and _local_ref(node.get("target")) in names):
            allowed.add(id(node["target"]))
    return refs <= allowed


def _empty_list_type(name, hints, body, fallback, appends) -> str:
    """The declared type of `let/var name = []`, taken from where the binding
    flows (`_v3_flow_hints` / `_method_flow_hints`: a declared return, a
    parameter, a record field, another binding it is assigned to or pushed
    into), else from what is pushed or concatenated into it. Go fixes a
    composite literal's element type at the literal and never from a later
    `append` (issue #2898). Untyped empty lists assigned to one another
    share their evidence and their type (`_empty_list_class`). Two
    disagreeing targets are refused. With no evidence at all, bindings only
    sized, appended to or assigned to one another keep `fallback`, the slice
    main gave them; any other read is refused, as the wasm tier refuses it,
    rather than emitted as a list `go build` then rejects where it is used.
    `name` is the binding's key in `hints` (`name#2` for a second binding of
    one name); the refusals print the source name."""
    def is_list(t):
        return (isinstance(t, str) and t.startswith("List[") and t.endswith("]")
                and not _v3_has_any(t))
    label = name.split("#")[0] if isinstance(name, str) else name
    group = _empty_list_class(name, body)
    for evidence in (getattr(hints, "targets", {}), getattr(hints, "pushed", {})):
        found = []
        for member in sorted(group, key=lambda m: m != name):
            seen = evidence.get(member, [])
            for t in (seen if isinstance(seen, list) else [seen]):
                if is_list(t) and t not in found:
                    found.append(t)
        if len(found) > 1:
            raise EmitError(
                "an untyped empty list literal has conflicting expected List "
                f"types: `{label} = []` flows into {' and '.join(sorted(found))} - "
                f"annotate it (`var {label}: List[T] = []`)")
        if found:
            return found[0]
    if _only_sized_or_appended(group, body, appends):
        return fallback
    raise EmitError(
        "an untyped empty list literal needs an expected List type: "
        f"no typed target found for `{label} = []` - "
        f"annotate it (`var {label}: List[T] = []`)")


def _shares_fields(node, ctx) -> bool:
    """Is `node` a record literal whose field-set several declared records
    share, or a list literal with one such item?"""
    if not isinstance(node, dict):
        return False
    if node.get("kind") == "list":
        return any(_shares_fields(item, ctx) for item in node.get("items") or [])
    if node.get("kind") != "record":
        return False
    key = tuple(sorted(k for k, _ in node.get("fields") or []))
    return len(ctx.records_with_fields.get(key, [])) > 1


def _go_v3_stmt(node: dict, ctx: _V3GoCtx, out: list, indent: int, *, t_name=None) -> None:
    pad = "\t" * indent
    step = node.get("step")
    if step == "let":
        name = _v3_ident(node.get("name"), "binding")
        inferred = _go_v3_infer_type(node.get("value"), ctx)
        value_node = node.get("value") or {}
        key = ctx.flow_hints.key(node)  # the hints are keyed by binding
        if inferred is None and value_node.get("kind") in ("var", "name") \
                and (value_node.get("name") or value_node.get("id")) == "None":
            # a bare `None` infers nothing; it is an `Opt` of what it flows into
            filled = _v3_fill_erased("Opt[any]", ctx.flow_hints.get(key))
            inferred = filled if filled != "Opt[any]" else None
        if _v3_has_any(inferred):
            inferred = _v3_fill_erased(
                inferred, ctx.flow_hints.get(key), ctx.types)
        if inferred is None and value_node.get("kind") == "list" \
                and not value_node.get("items"):
            inferred = _empty_list_type(key, ctx.flow_hints,
                                        ctx.flow_hints.body, "List[any]", True)
        # A literal two records share the fields of (or a list of them) takes
        # the type the binding is handed on to (`xs.push(pair)`, `return
        # pair`), but only when every hand-on agrees: a binding handed to two
        # records is refused below rather than given whichever came first.
        if inferred is None and _shares_fields(value_node, ctx):
            offered = ctx.flow_hints.targets.get(key, [])
            if len(offered) == 1 and isinstance(offered[0], str):
                inferred = offered[0]
        if inferred is not None:
            ctx.var_types[node.get("name")] = inferred
        value = _go_v3_expr(node.get("value"), ctx, inferred)
        # A bare integer/float literal binding defaults to Go `int`/`float64`
        # via `:=`, which then mismatches the int64/float64 the tier uses for
        # Int/Float. Pin the type so later arithmetic against typed values (a
        # function parameter, a loop element) stays well-typed.
        go_t = _go_v3_type(inferred, ctx.types) if inferred else ""
        if go_t in ("int64", "float64"):
            out.append(f"{pad}var {name} {go_t} = {value}")
        elif inferred and _go_v3_is_interface(inferred, ctx.types):
            # A user-variant binding must hold its *interface* type, not the
            # concrete case struct `:=` would infer (e.g. `OutcomeFound`)
            # — otherwise a later `match` type-switch on it is a Go compile
            # error ("not an interface") and never discriminates (item 280).
            # Opt and Result are two-value structs now (item 434 (d)) so `:=`
            # would already infer the right `RevlOpt[T]` / `RevlResult[T, E]`,
            # but pinning the declared type is still correct and keeps a bare
            # `None` / `Err(..)` binding well-typed.
            out.append(f"{pad}var {name} {go_t} = {value}")
        elif name == "_":
            # the blank identifier declares nothing: `_ := v` is no new
            # variable, and `_ = _` reads `_` as a value (issue #3074)
            out.append(f"{pad}_ = {value}")
        else:
            out.append(f"{pad}{name} := {value}")
        if name != "_":
            out.append(f"{pad}_ = {name}")
    elif step == "assign":
        raw = node.get("name")
        name = _v3_ident(raw, "binding")
        builder = ctx.str_builders.get(raw)
        parsed = (_v3_str_concat_pieces(node.get("value"), raw)
                  if builder else None)
        if parsed is not None:
            # inside the loop the accumulator lives in the Builder, so the
            # rebind is just what this step appends (item 434 (e))
            for piece in parsed[1]:
                out.append(f"{pad}{builder}.WriteString({_go_v3_expr(piece, ctx)})")
            return
        destructive = _go_v3_self_rebind(node, ctx, name)
        if destructive is not None:
            out.append(f"{pad}{destructive}")
        else:
            value = _go_v3_expr(node.get("value"), ctx, ctx.var_types.get(raw))
            out.append(f"{pad}{name} = {value}")
    elif step == "return":
        if node.get("expr") is None:
            out.append(f"{pad}return")
        else:
            out.append(f"{pad}return {_go_v3_expr(node['expr'], ctx, ctx.ret_type)}")
    elif step == "if":
        out.append(f"{pad}if {_go_v3_expr(node['cond'], ctx)} {{")
        for child in node.get("then") or []:
            _go_v3_stmt(child, ctx, out, indent + 1, t_name=t_name)
        if node.get("else"):
            out.append(f"{pad}}} else {{")
            for child in node["else"]:
                _go_v3_stmt(child, ctx, out, indent + 1, t_name=t_name)
        out.append(f"{pad}}}")
    elif step == "while":
        _guard_frame_neutral_loop(node.get("body"))
        opened = _go_v3_open_builders(node, ctx, out, pad)
        scan = ctx.scan_loops.get(id(node))
        if scan is None:
            out.append(f"{pad}for {_go_v3_expr(node['cond'], ctx)} {{")
            for child in node.get("body") or []:
                _go_v3_stmt(child, ctx, out, indent + 1, t_name=t_name)
            out.append(f"{pad}}}")
        else:
            # item 434 (c) stage two: the loop runs exactly once per code point
            # of `text`, so `range` is the same loop and hands the rune over
            # instead of making every read walk the string again.
            text, index = scan
            rune = f"_revlR{ctx.scan_seq}"
            ctx.scan_seq += 1
            ctx.scan_cursors[(text, index)] = rune
            out.append(f"{pad}for _, {rune} := range "
                       f"{_v3_ident(text, 'binding')} {{")
            out.append(f"{pad}\t_ = {rune}")
            for child in node.get("body") or []:
                _go_v3_stmt(child, ctx, out, indent + 1, t_name=t_name)
            out.append(f"{pad}}}")
            del ctx.scan_cursors[(text, index)]
        _go_v3_close_builders(opened, ctx, out, pad)
    elif step == "for":
        _guard_frame_neutral_loop(node.get("body"))
        bind = _v3_ident(node.get("bind"), "loop binding")
        it_node = node.get("iterable")
        it_t = _go_v3_infer_type(it_node, ctx)
        if isinstance(it_t, str) and it_t.startswith("List[") and it_t.endswith("]"):
            ctx.var_types[node.get("bind")] = it_t[5:-1]
        opened = _go_v3_open_builders(node, ctx, out, pad)
        out.append(f"{pad}for _, {bind} := range {_go_v3_expr(it_node, ctx)} {{")
        out.append(f"{pad}\t_ = {bind}")
        for child in node.get("body") or []:
            _go_v3_stmt(child, ctx, out, indent + 1, t_name=t_name)
        out.append(f"{pad}}}")
        _go_v3_close_builders(opened, ctx, out, pad)
    elif step == "break":
        out.append(f"{pad}break")
    elif step == "continue":
        out.append(f"{pad}continue")
    elif step == "expr":
        out.append(f"{pad}_ = {_go_v3_expr(node['expr'], ctx)}")
    elif step == "assert":
        expr = _go_v3_expr(node["expr"], ctx)
        out.append(f"{pad}if !({expr}) {{")
        if t_name:
            out.append(
                f'{pad}\t{t_name}.Fatalf("assertion failed: %s", {_go_string(expr)})')
        else:
            # issue #1356: an `assert` in an ORDINARY `fn` body, which the
            # emitted test receiver never reaches. This arm defaulted to the
            # bare name `t` and emitted `t.Fatalf(...)` into a function with
            # no `*testing.T` in scope, so the package did not compile. Every
            # other tier answers a plain-fn assert with a runtime fault
            # (python `assert`, typescript `throw`, java `AssertionError`);
            # `panic` is go's.
            out.append(
                f'{pad}\tpanic("assertion failed: " + {_go_string(expr)})')
        out.append(f"{pad}}}")
    else:
        raise EmitError(f"unsupported v3 statement step {step!r}")


def _go_v3_test_name(name, used: set) -> str:
    raw = name if isinstance(name, str) else str(name)
    base = "Test"
    for part in re.split(r"[^A-Za-z0-9]+", raw):
        if part:
            base += part[:1].upper() + part[1:]
    if base == "Test":
        base = "TestCase"
    candidate = base
    i = 1
    while candidate in used:
        i += 1
        candidate = f"{base}{i}"
    used.add(candidate)
    return candidate


def _emit_v3_go_generic_variant(gname: str, spec: dict, types: dict) -> list[str]:
    """A generic user variant as Go generics (issue #2471): the interface and
    every case struct take the variant's type parameters, and the marker method
    names them, so `MbJj[int64]` is an `Mb[int64]` and not an `Mb[string]`."""
    params = [_v3_ident(p, "type parameter") for p in spec["params"]]
    decl = ", ".join(f"{p} any" for p in params)
    use = ", ".join(params)
    marker = f"is{gname}"
    out = [f"// {gname} is a sealed generic sum type (revl ADT); {marker}() seals it.",
           f"type {gname}[{decl}] interface {{ {marker}({use}) }}"]
    for case in spec.get("cases") or []:
        cstruct = f"{gname}{case.get('name')}"
        payload = case.get("payload")
        if payload is None:
            out.append(f"type {cstruct}[{decl}] struct{{}}")
        else:
            out.append(f"type {cstruct}[{decl}] struct {{ Value {_go_v3_type(payload, types)} }}")
        out.append(f"func ({cstruct}[{use}]) {marker}({use}) {{}}")
    out.append("")
    return out


def _emit_v3_go_types(types: dict) -> list[str]:
    out: list[str] = []
    for name, spec in types.items():
        gname = _v3_ident(name, "type name")
        if spec.get("kind") == "record":
            out.append(f"type {gname} struct {{")
            # Exported + json-tagged on EVERY path (item 390): `encoding/json`
            # ignores unexported fields, so a record must expose exported Go
            # fields to marshal at all, and the `json:"<revl-name>"` tag pins the
            # wire key to the source field name so json_stringify(record) is
            # byte-identical to py/ts. (Formerly only the placement/bridge path
            # tagged these; the pure tier left them unexported, which is the `{}`
            # defect this fixes.) Guard against two source fields colliding onto
            # one exported Go identifier — that would silently drop a field.
            seen: dict[str, str] = {}
            for field, ftype in (spec.get("fields") or {}).items():
                gfield = _v3_field_ident(field)
                if gfield in seen:
                    raise EmitError(
                        f"record {name!r}: fields {seen[gfield]!r} and {field!r} "
                        f"both lower to the exported Go field {gfield!r}; rename "
                        "one so record fields stay distinct on the go tier")
                seen[gfield] = field
                out.append(f"\t{gfield} {_go_v3_type(ftype, types)}"
                           f" `json:\"{field}\"`")
            out.append("}")
            out.append("")
        elif spec.get("kind") == "variant" and spec.get("params"):
            out.extend(_emit_v3_go_generic_variant(gname, spec, types))
        elif spec.get("kind") == "variant":
            marker = f"is{gname}"
            out.append(f"// {gname} is a sealed sum type (revl ADT); {marker}() seals it.")
            out.append(f"type {gname} interface {{ {marker}() }}")
            for case in spec.get("cases") or []:
                cname = case.get("name")
                cstruct = f"{gname}{cname}"
                payload = case.get("payload")
                if payload is None:
                    out.append(f"type {cstruct} struct{{}}")
                else:
                    out.append(f"type {cstruct} struct {{ Value {_go_v3_type(payload, types)} }}")
                out.append(f"func ({cstruct}) {marker}() {{}}")
            out.append("")
        else:
            raise EmitError(f"unsupported v3 type kind {spec.get('kind')!r} for {name!r}")
    return out


# item 378 Stage 5: package-level config seam for document-global config
# externs. Mirrors the py tier's `_REVL_EXTERN_CONFIG` map + fail-loud
# `_revl_extern_config` helper: a mutable package-global config map, keyed by
# extern name, that a composition driver fills at plug time, and a lookup that
# PANICS, naming the extern, when a required (non-defaulted) field is absent,
# instead of handing the body a zero value that fails opaquely later. A
# defaults-only extern still resolves to its defaults driver-free. The string
# joins are open-coded so the seam needs no `strings` import (the extern body's
# own imports are hoisted separately). Emitted only when a config extern is
# present, so a no-config program is byte-identical.
_GO_EXTERN_CONFIG_SCAFFOLD = [
    "var _REVL_EXTERN_CONFIG = map[string]map[string]any{}",
    "",
    "func _revlExternConfig(name string, required []string, "
    "defaults map[string]any) map[string]any {",
    "\tout := map[string]any{}",
    "\tfor k, v := range defaults {",
    "\t\tout[k] = v",
    "\t}",
    "\tcfg, ok := _REVL_EXTERN_CONFIG[name]",
    "\tif !ok {",
    "\t\tif len(required) > 0 {",
    "\t\t\tmsg := \"\"",
    "\t\t\tfor i, f := range required {",
    "\t\t\t\tif i > 0 {",
    "\t\t\t\t\tmsg += \", \"",
    "\t\t\t\t}",
    "\t\t\t\tmsg += f",
    "\t\t\t}",
    "\t\t\tpanic(\"config extern `\" + name + \"` called before plug-time \" +",
    "\t\t\t\t\"configuration was installed (required config: \" + msg + \"); \" +",
    "\t\t\t\t\"configure it through the run driver's config seam\")",
    "\t\t}",
    "\t\treturn out",
    "\t}",
    "\tmissing := \"\"",
    "\tn := 0",
    "\tfor _, f := range required {",
    "\t\tif _, present := cfg[f]; !present {",
    "\t\t\tif n > 0 {",
    "\t\t\t\tmissing += \", \"",
    "\t\t\t}",
    "\t\t\tmissing += f",
    "\t\t\tn++",
    "\t\t}",
    "\t}",
    "\tif n > 0 {",
    "\t\tpanic(\"config extern `\" + name + \"` called before plug-time \" +",
    "\t\t\t\"configuration was installed (missing required config: \" + "
    "missing + \")\")",
    "\t}",
    "\tfor k, v := range cfg {",
    "\t\tout[k] = v",
    "\t}",
    "\treturn out",
    "}",
    "",
]


def _go_extern_config_bind(ext: dict) -> str:
    """The `_revl_config := ...` first-body line for a config extern, or None.
    `_revl_config` is a `map[string]any`; the verbatim @go body reads a field as
    `_revl_config["field"]` and asserts its type, exactly as the py body reads
    the resolved dict."""
    schema = ext.get("config")
    if not schema:
        return None
    name = ext.get("name")
    required = [f["name"] for f in schema if f.get("default") is None]
    defaults = {f["name"]: f["default"] for f in schema
                if f.get("default") is not None}
    req_lit = "[]string{%s}" % ", ".join(_go_string(f) for f in required)
    return (f"_revl_config := _revlExternConfig("
            f"{_go_string(name)}, {req_lit}, {_go_literal(defaults)})")


def _service_emission(node):
    """Issue #2345: the (key, method, service) of an `emit` that crosses
    through a required service or an instance provision (the py tier's
    `_ServiceProxy` and `_SpawnRecorder` paths), or None for an extern call,
    which its own definition wrapper journals."""
    if not isinstance(node, dict) or node.get("kind") != "call":
        return None
    callee = node.get("callee")
    if isinstance(callee, dict):
        target = callee.get("target")
        if callee.get("kind") != "field" or not isinstance(target, dict) \
                or target.get("kind") != "instance-get":
            return None
        service = target.get("service")
        return (str(target.get("key") or "instance"), str(callee.get("name")),
                service if isinstance(service, str) else "")
    target = node.get("target")
    if "method" not in node or not isinstance(target, dict) \
            or target.get("kind") != "req":
        return None
    key = str(target.get("name") or "call")
    service = _REQ_SERVICE.get(key)
    return (key, str(node["method"]), service if isinstance(service, str) else "")


def _journal_service_emit(node, emit_call: str) -> str:
    """In record mode, route a service emission through revlJournalEmission
    so its start record is durable before the call (issue #2345)."""
    desc = _service_emission(node) if _RECORD_MODE else None
    if desc is None:
        return emit_call
    global _COMP_NEEDS_TEARDOWN
    _COMP_NEEDS_TEARDOWN = True
    key, method, service = desc
    return "revlJournalEmission(%s, %s, %s, func() { %s })" % (
        _go_string(key), _go_string(method), _go_string(service), emit_call)


def _is_emission_method(services: dict, service, method: str) -> bool:
    """Whether `service.method` is declared `emission` in the service table:
    a compensation through a service is journalled only then, as py's
    `_ServiceProxy` wraps only the service's `emission` methods."""
    spec = (((services or {}).get(service) or {}).get("methods") or {}).get(method)
    return bool(isinstance(spec, dict) and spec.get("emission"))


def _journal_service_comp(node, call: str) -> str:
    """A compensation through a service `emission` method, journalled like an
    `emit` (issue #2345); any other compensation is left as it is."""
    desc = _service_emission(node) if _RECORD_MODE else None
    if desc is None or not _is_emission_method(_SERVICES, desc[2], desc[1]):
        return call
    return _journal_service_emit(node, call)


def _emit_v3_go_journalled_emission(name: str, params: str, arg_list: str,
                                     sig_ret: str) -> tuple[list[str], str]:
    """Issue #2345: in record mode an `extern emission fn` is journalled before
    its body runs. The declared name becomes a wrapper that writes the durable
    start record (`revlRecordEmissionStart`, which panics when the record cannot
    be made durable), calls the body under an inner name, then settles the
    record. Every call site, statement or value position, goes through it.
    Returns the wrapper lines and the inner name the body is emitted under."""
    inner = f"revlEmission_{name}"
    lines = [f"func {name}({params}){sig_ret} {{",
             f"\t_revlEm := revlRecordEmissionStart("
             f"{_go_string(name)}, {_go_string(name)}, \"\")",
             "\t_revlOK := false",
             "\tdefer revlEmissionFailedUnless(_revlEm, &_revlOK)"]
    if sig_ret:
        lines.append(f"\t_revlOut := {inner}({arg_list})")
    else:
        lines.append(f"\t{inner}({arg_list})")
    lines.append("\t_revlOK = true")
    lines.append('\trevlRecordEmissionOutcome(_revlEm, "emission-complete")')
    if sig_ret:
        lines.append("\treturn _revlOut")
    lines.extend(["}", ""])
    return lines, inner


def _v3_extern_param(ext_name: object, pname: object) -> str:
    """The Go spelling of a parameter of an extern with an inline `@go` body
    (issue #3620). The body is host text copied verbatim and names its
    parameters itself, so they keep their spelling: no predeclared rung (a
    parameter `max` was emitted `max_` while its body read the builtin `max`)
    and no emitter-reserved rung. A spelling Go cannot bind as a parameter (a
    language keyword), or one in the emitter's helper namespace
    (`_REVL_HELPER_PREFIX_RE`, which the config/secret seams bind inside the
    same body), cannot keep it, so it is refused at emit naming the extern,
    the parameter and the tier rather than renamed away from the body's
    spelling. Predeclared names (`max`, `len`, ...) bind fine as Go parameters
    and are kept verbatim; the literals `nil`/`true`/`false`/`iota` do not,
    because the journalled wrapper writes a bare `false` in the same scope."""
    if not isinstance(pname, str) or not _RAW_IDENT_RE.match(pname):
        raise EmitError(
            f"extern `{ext_name}`: invalid extern parameter identifier: {pname!r}")
    if pname in _GO_LANGUAGE_KEYWORDS or pname in ("nil", "true", "false", "iota"):
        why = "is a Go keyword or literal"
    elif _REVL_HELPER_PREFIX_RE.match(pname) is not None:
        why = "is in the emitter's helper namespace"
    else:
        return pname
    raise EmitError(
        f"extern `{ext_name}` parameter {pname!r} {why}, so the go tier cannot "
        "keep the spelling its inline @go body uses: rename the parameter")


def _emit_v3_go_externs(externs: list, ctx: _V3GoCtx,
                        journal: bool = False) -> list[str]:
    """`journal` (record mode on the component tier, issue #2345) wraps each
    `extern emission fn` so its durable start record is written first."""
    global _COMP_NEEDS_TEARDOWN
    out: list[str] = []
    # item 378 Stage 5: emit the config seam once, before the externs, when any
    # extern carries a config schema (byte-identical when none do).
    if any(ext.get("config") for ext in externs):
        out.extend(_GO_EXTERN_CONFIG_SCAFFOLD)
    for ext in externs:
        name = _v3_ident(ext.get("name"), "extern name")
        ret = _go_v3_type(ext.get("returns"), ctx.types)
        sig_ret = f" {ret}" if ret else ""
        bodies = ext.get("bodies") or {}
        # Require a native @go body — like the rust (@rs) and java (@java) tiers.
        # Never fall back to another tier's body: emitting @ts text as Go only
        # "works" for trivial expressions and would silently ship broken Go for
        # anything else. A missing @go body is a portability boundary, not a gap.
        if "go" not in bodies:
            raise EmitError(
                f"extern `{name}` has no @go body — not portable to this backend "
                f"(available: {', '.join(sorted(bodies)) or 'none'})"
            )
        body = bodies["go"].strip()
        # #3162/#3166: refuse a body Go reads as unbalanced, and split on
        # newlines only so a comment cannot become a statement. Before the
        # journalled/secret wrappers so the body is checked once.
        _body_lines, check_host_body = _host_body_scanner()
        check_host_body("go", body,
                        where=f"extern `{ext.get('name')}`", error=EmitError)
        # issue #3620: an inline @go body spells its parameters by their source
        # names, so both the signature and the forward list keep that spelling
        # (`_v3_extern_param` refuses a name Go cannot bind, by name).
        params = ", ".join(
            f"{_v3_extern_param(ext.get('name'), p.get('name'))} {_go_v3_type(p.get('type'), ctx.types)}"
            for p in ext.get("params") or []
        )
        # item 421 F6: an extern whose DECLARED return was `Secret[T]` is the
        # ORIGIN — where the value enters the value world, the case a
        # receiver-end marking misses (`let t = emit mint(); effect
        # pool.execute(t)`). `taint.py` strips the qualifier before lowering, so
        # `secret_return` is the only surviving record of it. The verbatim @go
        # body owns its own `return` statements, so it moves into an inner
        # function and the declared name becomes the one-line marking wrapper —
        # every call site is covered without the body being rewritten. Absent
        # unless the author declared it.
        arg_list = ", ".join(
            _v3_extern_param(ext.get("name"), p.get("name"))
            for p in ext.get("params") or [])
        if journal and ext.get("class") == "emission":
            # the WAL sink rides with the teardown preamble; ask for it
            _COMP_NEEDS_TEARDOWN = True
            wrapper, name = _emit_v3_go_journalled_emission(
                name, params, arg_list, sig_ret)
            out.extend(wrapper)
        if ext.get("secret_return") and ret:
            out.append(f"func {name}({params}){sig_ret} {{")
            out.append(f"\treturn revlSecretResult(revlSecret_{name}({arg_list}))")
            out.append("}")
            out.append("")
            name = f"revlSecret_{name}"
        out.append(f"func {name}({params}){sig_ret} {{")
        # item 378 Stage 5: a config extern binds `_revl_config` as the first
        # body line; None for a no-config extern (byte-identical body splice).
        config_bind = _go_extern_config_bind(ext)
        if config_bind:
            out.append("\t" + config_bind)
        body_lines = _hoist_go_imports(body, ctx, ext.get("name")) if body else []
        if body_lines:
            for line in body_lines:
                out.append("\t" + line.rstrip())
        else:
            out.append("\t// (empty extern body)")
        out.append("}")
        out.append("")
    return out


# A verbatim extern body cannot spell its own `import` (Go allows imports only
# at file scope, and the emitter hoists the module's imports into one block).
# The seam is a directive line, `//revl:import [alias] <path>`, that a @go
# body places among its statements: the emitter records the import spec on the
# module's import set and drops the directive from the emitted function body.
# It is a comment to Go's own lexer, so a body that skipped emit (e.g. copied
# by hand) still compiles; here it is structured data the emitter acts on.
# A line whose first word is the directive's name but that does not parse (a
# missing or empty path, a stray token, a keyword alias) is an EmitError naming
# the line: kept as a comment it would compile and silently drop the import. A
# longer word (`//revl:imported ...`) is an ordinary comment and stays.
_GO_IMPORT_DIRECTIVE_NAME = "//revl:import"
_GO_IMPORT_DIRECTIVE_WORD = re.compile(r'^//revl:import(?:\s|$)')
_GO_IMPORT_DIRECTIVE = re.compile(
    r'^//revl:import\s+(?:(?P<alias>[A-Za-z_]\w*|\.)\s+)?'
    r'(?P<path>"[^"\s]+"|[^"\s]+)$'
)
# The 25 Go keywords: none can name an import (`_` and `.` are not keywords).
_GO_LANGUAGE_KEYWORDS = frozenset({
    "break", "case", "chan", "const", "continue", "default", "defer", "else",
    "fallthrough", "for", "func", "go", "goto", "if", "import", "interface",
    "map", "package", "range", "return", "select", "struct", "switch", "type",
    "var",
})


def _hoist_go_imports(body: str, ctx: "_V3GoCtx", extern: str) -> list[str]:
    """Split a @go extern body into emittable lines, pulling any
    `//revl:import [alias] <path>` directive out to the module import set (ctx)."""
    body_lines, _check_host_body = _host_body_scanner()
    kept: list[str] = []
    for line in body_lines(body):
        if _GO_IMPORT_DIRECTIVE_WORD.match(line.strip()):
            spec = _go_import_spec(line.strip(), extern)
            ctx.extern_imports.add(spec)
            ctx.extern_import_sources.setdefault(
                spec, f"extern `{extern}`: {line.strip()!r}")
            continue
        kept.append(line)
    return kept


def _go_import_spec(directive: str, extern: str) -> str:
    """The Go import spec (`"time"`, `tm "time"`, `. "strings"`) a
    `//revl:import [alias] <path>` directive line asks for; EmitError when the
    line does not parse or its alias is a Go keyword."""
    m = _GO_IMPORT_DIRECTIVE.match(directive)
    if not m:
        raise EmitError(
            f"extern `{extern}`: malformed `{_GO_IMPORT_DIRECTIVE_NAME}` "
            f"directive in its @go body: {directive!r} (expected "
            f"`{_GO_IMPORT_DIRECTIVE_NAME} [alias] <path>`)")
    alias = m.group("alias")
    if alias in _GO_LANGUAGE_KEYWORDS:
        raise EmitError(
            f"extern `{extern}`: a `{_GO_IMPORT_DIRECTIVE_NAME}` directive in "
            f"its @go body names its import with the Go keyword `{alias}`: "
            f"{directive!r}")
    path = m.group("path")
    import_path = path if path.startswith('"') else f'"{path}"'
    return f"{alias} {import_path}" if alias else import_path


def _go_import_name(spec: str) -> str:
    """The file-scope name a Go import spec binds: its alias, else the last
    element of its path (`_` and `.` bind none of their own)."""
    head, _, rest = spec.strip().partition(" ")
    if rest:
        return head
    return head.strip('"').rsplit("/", 1)[-1]


def _go_refuse_extern_alias_clash(preamble: list[str], ctx: "_V3GoCtx") -> None:
    """EmitError when a `//revl:import` alias names a package the module's
    import block already binds to a different spec: one the preamble imports
    (`fmt "strings"` beside `"fmt"`), or another directive's (`tm "time"` and
    `tm "text/template"`). The same spec twice is one import and stays fine."""
    specs = {line.strip() for line in preamble if line.strip()}
    specs |= ctx.extern_imports
    for spec in sorted(ctx.extern_imports):
        if " " not in spec:
            continue
        alias = _go_import_name(spec)
        if alias in ("_", "."):
            continue
        for other in sorted(specs):
            if other != spec and _go_import_name(other) == alias:
                raise EmitError(
                    f"{ctx.extern_import_sources.get(spec, spec)}: the "
                    f"`{_GO_IMPORT_DIRECTIVE_NAME}` alias `{alias}` is already "
                    f"bound to `{other}` in this module's import block")


def _emit_v3_go_functions(functions: list, ctx: _V3GoCtx) -> list[str]:
    out: list[str] = []
    for fn in functions:
        name = _v3_ident(fn.get("name"), "function name")
        ctx.var_types = {p.get("name"): p.get("type") for p in fn.get("params") or []}
        ctx.ret_type = fn.get("returns")
        ctx.flow_hints = _v3_flow_hints(fn.get("body") or [], ctx.ret_type, ctx)
        ctx.str_builders = {}
        ctx.str_builder_seq = 0
        ctx.reserved_idents = _go_v3_reserved_idents(fn)
        ctx.scan_loops = _v3_scan_loops(fn)
        ctx.scan_cursors = {}
        ctx.scan_seq = 0
        params = ", ".join(
            f"{_v3_ident(p.get('name'), 'parameter')} {_go_v3_type(p.get('type'), ctx.types)}"
            for p in fn.get("params") or []
        )
        ret = _go_v3_type(fn.get("returns"), ctx.types)
        sig_ret = f" {ret}" if ret else ""
        # issue #2495: a generic function declares its type parameters, each
        # constrained `any`. The body needs no tighter constraint: `==` on a
        # non-primitive operand already goes through `revlEq`.
        tparams = _v3_fn_type_params(fn, ctx.types)
        type_params = (
            "[" + ", ".join(f"{t} any" for t in tparams) + "]" if tparams else "")
        out.append(f"func {name}{type_params}({params}){sig_ret} {{")
        for stmt in fn.get("body") or []:
            _go_v3_stmt(stmt, ctx, out, 1)
        out.append("}")
        out.append("")
    return out


def _emit_v3_go_tests(tests: list, ctx: _V3GoCtx) -> list[str]:
    out: list[str] = []
    used: set = set()
    for test in tests:
        tname = _go_v3_test_name(test.get("name"), used)
        ctx.var_types = {}
        ctx.ret_type = None
        ctx.flow_hints = _v3_flow_hints(test.get("body") or [], None, ctx)
        ctx.str_builders = {}
        ctx.str_builder_seq = 0
        ctx.scan_loops = _v3_scan_loops(test)
        ctx.scan_cursors = {}
        ctx.scan_seq = 0
        # `revlT` (not `t`) so a user binding named `t` can't shadow it.
        out.append(f"func {tname}(revlT *testing.T) {{")
        for stmt in test.get("body") or []:
            _go_v3_stmt(stmt, ctx, out, 1, t_name="revlT")
        out.append("}")
        out.append("")
    return out


# The witnessed/compensation teardown accumulator (items 243/247, docs/
# design/teardown-contract.md) — the go mirror of backends/python/runtime.py's
# `Frame`. One `RevlFrame` per activation, created at the top of `Apply`
# whenever the component uses a witnessed effect or a compensation; a
# component using neither never allocates one (byte-identical emission).
#
# `committed` is written exactly once, synchronously, by the commit-marker
# inverse (`_revlFrame.commit()`, returned as Apply's own outer Inverse — see
# `_emit_component`) before any other registered inverse in this activation's
# stack runs; every later read (from the SAME unwind, the SAME goroutine) is
# therefore ordered after that write by plain program order, with no data
# race and no lock needed on the field itself.
#
# Phase 2 (`runCompensationPhase`) is registered as the FIRST `ctx.Effect`
# call, so on stc-go's LIFO unwind it is the LAST inverse to run in this
# activation's stack — after every bracket/transactional inverse and every
# compensation's Phase-1 enqueue have already happened, i.e. Phase 1 always
# completes in full before Phase 2 starts (docs/design/teardown-contract.md,
# "why two phases", reason 1).
_TEARDOWN_PREAMBLE = '''// ---- witnessed/compensation teardown accumulator (items 243/247, docs/design/teardown-contract.md) ----

// RevlTeardownRecord is one entry of the merged residue schema (docs/design/
// teardown-contract.md, "the merged residue schema"): a Phase-1 inverse that
// failed (`bracket-fault` / `restore-residue`) or a Phase-2 compensation that
// failed, timed out, or was never attempted (`compensation-residue`).
type RevlTeardownRecord struct {
	Kind           string // "restore-residue" | "bracket-fault" | "compensation-residue"
	CrossingKey    string
	CrossingMethod string
	AttemptedCall  string
	AttemptedPhase int    // 1 or 2
	ErrorType      string // e.g. "panic" | "deadline-expired" | "per-call-timeout"
	ErrorMessage   string
	Outcome        string // "failed" | "unknown" | "not-attempted"
	Referent       string // what is still out in the world
	Hint           string // recovery hint for the operator
}

// revlCompEntry is one queued Phase-2 compensation: the offsetting call,
// captured at registration (`emit X compensate Y`), never re-read at
// teardown (docs/design/teardown-contract.md, "no data hazard").
type revlCompEntry struct {
	key    string
	method string
	run    func() error
}

// RevlFrame is one component activation's teardown accumulator: the
// commit-vs-abort bit, the Phase-2 compensation queue, and the surfaced
// residue. Bracket inverses need none of this — they stay plain `ctx.Effect`
// disposers, unchanged.
type RevlFrame struct {
	committed bool // see the package-level note above: single-writer, no lock
	mu        sync.Mutex
	pending   []revlCompEntry
	residue   []RevlTeardownRecord
}

func newRevlFrame() *RevlFrame {
	return &RevlFrame{}
}

// commit flips the discriminator a clean unload reads (item 243 decision 1,
// the go mirror of `Frame._committed`/`Frame.drain`): every transactional
// entry and every compensation observes `committed == true` from here on,
// meaning discharge instead of replay/run.
func (f *RevlFrame) commit() {
	f.committed = true
}

// enqueue defers one compensation to Phase 2 (item 247): called from a
// compensation's inverse when the activation is aborting, never on a commit
// (the commit branch returns before reaching this). Entries queue in the
// order stc-go's unwind visits them, which is already reverse-registration
// (LIFO) order — "LIFO within itself" (docs/design/teardown-contract.md)
// falls out for free from the enqueue order, no re-sorting needed.
func (f *RevlFrame) enqueue(key, method string, run func() error) {
	f.mu.Lock()
	f.pending = append(f.pending, revlCompEntry{key: key, method: method, run: run})
	f.mu.Unlock()
}

func (f *RevlFrame) recordResidue(rec RevlTeardownRecord) {
	f.mu.Lock()
	f.residue = append(f.residue, rec)
	f.mu.Unlock()
}

// Residue is a snapshot of the merged residue records this activation's
// abort teardown surfaced (docs/design/teardown-contract.md, "surface
// (residue)"). Empty on a clean commit or when nothing failed.
func (f *RevlFrame) Residue() []RevlTeardownRecord {
	f.mu.Lock()
	defer f.mu.Unlock()
	out := make([]RevlTeardownRecord, len(f.residue))
	copy(out, f.residue)
	return out
}

// revlNoCompensationBound is the "0 means no bound" sentinel: a Duration long
// enough that a timer armed with it never meaningfully fires (~292 years),
// so `runOneCompensation`'s select always resolves via the real call instead.
const revlNoCompensationBound = time.Duration(1<<63 - 1)

// revlEnvDurationMS reads a `REVL_*_MS` env var once per call (docs/design/
// teardown-contract.md, "Budget values… read once at activation"; reading it
// per Phase-2 run is equivalent for a value that a process never mutates
// mid-run, and keeps the accumulator free of package-level init ordering).
// Unset or unparsable falls back to `defaultMS`; `"0"` returns 0, the
// caller's "no bound" signal.
func revlEnvDurationMS(name string, defaultMS int64) time.Duration {
	v, ok := os.LookupEnv(name)
	if !ok || v == "" {
		return time.Duration(defaultMS) * time.Millisecond
	}
	n, err := strconv.ParseInt(v, 10, 64)
	if err != nil || n < 0 {
		return time.Duration(defaultMS) * time.Millisecond
	}
	return time.Duration(n) * time.Millisecond
}

// runCompensationPhase is Phase 2 of the two-phase abort (docs/design/
// teardown-contract.md): best-effort, bounded, and it never runs on a clean
// commit (a5a — discharge, the queue is simply never drained). Every queued
// compensation not yet started when the budget expires is recorded
// `compensation-residue` with `error: deadline-expired`, `attempted: false` —
// every skip is recorded, nothing silently dropped.
func (f *RevlFrame) runCompensationPhase() {
	if f.committed {
		return
	}
	f.mu.Lock()
	pending := f.pending
	f.pending = nil
	f.mu.Unlock()
	if len(pending) == 0 {
		return
	}

	budgetMS := revlEnvDurationMS("REVL_COMPENSATION_BUDGET_MS", 5000)
	perCallMS := revlEnvDurationMS("REVL_COMPENSATION_PER_CALL_MS", 1000)
	hasDeadline := budgetMS != 0
	var deadline time.Time
	if hasDeadline {
		deadline = time.Now().Add(budgetMS)
	}

	for _, entry := range pending {
		if hasDeadline && !time.Now().Before(deadline) {
			f.recordResidue(RevlTeardownRecord{
				Kind: "compensation-residue", CrossingKey: entry.key, CrossingMethod: entry.method,
				ErrorType: "deadline-expired",
				ErrorMessage: "the phase-2 compensation budget (REVL_COMPENSATION_BUDGET_MS) expired " +
					"before this compensation started",
				Outcome: "not-attempted", AttemptedPhase: 2, Referent: entry.key,
				Hint: "the phase-2 budget expired before " + entry.key + "." + entry.method +
					" ran; verify and finish by hand",
			})
			continue
		}
		bound := revlNoCompensationBound
		if perCallMS != 0 {
			bound = perCallMS
		}
		if hasDeadline {
			if remaining := time.Until(deadline); remaining < bound {
				bound = remaining
			}
		}
		f.runOneCompensation(entry, bound)
	}
}

// runOneCompensation runs one Phase-2 compensation with go's normative
// in-call preemption: abandon-the-wait (docs/design/teardown-contract.md,
// per-tier table). The call runs in its own goroutine; the runtime waits up
// to `bound` and, on timeout, stops waiting and moves on to the next
// compensation — the call keeps running DETACHED, recorded `outcome:
// unknown` (the emission may still land after this abort completed).
//
// The goroutine MUST recover its own panic and route it over the channel
// (go's per-tier obligation, docs/design/teardown-contract.md, "Per-tier
// loop obligations"): an unrecovered panic in a detached goroutine kills the
// whole process, turning a best-effort phase into a crash. And abandonment
// relaxes seriality — once one compensation is abandoned and the next one
// starts, both may be running concurrently; "LIFO within itself" pins the
// START order of Phase-2 compensations only, never mutual exclusion.
func (f *RevlFrame) runOneCompensation(entry revlCompEntry, bound time.Duration) {
	done := make(chan error, 1) // buffered: an abandoned goroutine's send never blocks
	go func() {
		defer func() {
			if r := recover(); r != nil {
				done <- fmt.Errorf("panic: %v", r)
			}
		}()
		done <- entry.run()
	}()

	if bound < 0 {
		bound = 0
	}
	timer := time.NewTimer(bound)
	defer timer.Stop()
	select {
	case err := <-done:
		if err != nil {
			f.recordResidue(RevlTeardownRecord{
				Kind: "compensation-residue", CrossingKey: entry.key, CrossingMethod: entry.method,
				ErrorType: "compensation-failed", ErrorMessage: err.Error(),
				Outcome: "failed", AttemptedCall: entry.method, AttemptedPhase: 2, Referent: entry.key,
				Hint: "the compensation " + entry.key + "." + entry.method +
					" failed; verify and finish by hand",
			})
		}
	case <-timer.C:
		// abandon-the-wait: the call keeps running detached (its own
		// panic-guard already contains whatever it does).
		f.recordResidue(RevlTeardownRecord{
			Kind: "compensation-residue", CrossingKey: entry.key, CrossingMethod: entry.method,
			ErrorType:    "per-call-timeout",
			ErrorMessage: "compensation exceeded its per-call bound (REVL_COMPENSATION_PER_CALL_MS); abandoned in flight",
			Outcome:      "unknown", AttemptedCall: entry.method, AttemptedPhase: 2, Referent: entry.key,
			Hint: "the compensation " + entry.key + "." + entry.method +
				" was abandoned in flight; it may still land — verify by hand",
		})
	}
}
'''


# item 318: the extended teardown accumulator, emitted in place of the base
# preamble when some provide-METHOD registers a witnessed effect (per-tool-call
# H1). It adds, to the base `RevlFrame`, exactly the state the py reference tier
# carries in `Frame._deferred_transactional`/`_aborting` and disposes in
# `Frame.drain`:
#
#   * `aborting` — the session-level abort discriminator (item 245's reject
#     seam). A component that activated cleanly reaches `commit()` on ANY later
#     unload and would implicitly commit every parked inverse; `Abort()` sets
#     this first so `commit()` leaves `committed` false and each parked inverse
#     replays instead.
#   * `deferred` — the parked provide-method witnessed inverses. They are NOT
#     stc-go disposers (registering one as a sibling `ctx.Effect` after
#     activation lands it LATER in the LIFO stack than the commit marker, so a
#     clean unload runs it with `committed` still false and wrongly reverts the
#     deliverable — the disposal-ordering hazard). `commit()` (the commit
#     marker, which stc-go runs FIRST on unwind because it is registered LAST)
#     disposes them AFTER settling `committed`, the go mirror of `Frame.drain`
#     disposing `_deferred_transactional`.
#   * a package-level frame registry — the go mirror of the py tier's
#     `_frame_for_ctx`, the seam a session/test reaches a live frame through to
#     `Abort()` it before unload.
#
# The two field additions and the `commit()` rewrite mean the base preamble text
# cannot be reused verbatim; the injections below are exact-string replacements
# on the base so any drift in the base fails loudly at emit time.
_METHOD_WITNESSED_STRUCT_BASE = '''type RevlFrame struct {
	committed bool // see the package-level note above: single-writer, no lock
	mu        sync.Mutex
	pending   []revlCompEntry
	residue   []RevlTeardownRecord
}'''

_METHOD_WITNESSED_STRUCT_EXT = '''type RevlFrame struct {
	committed bool // see the package-level note above: single-writer, no lock
	aborting  bool // item 318: session-level abort seam — see (*RevlFrame).Abort
	mu        sync.Mutex
	pending   []revlCompEntry
	residue   []RevlTeardownRecord
	deferred  []func() error // item 318: parked provide-method witnessed inverses
}'''

_METHOD_WITNESSED_COMMIT_BASE = '''func (f *RevlFrame) commit() {
	f.committed = true
}'''

_METHOD_WITNESSED_COMMIT_EXT = '''func (f *RevlFrame) commit() {
	// item 318: an Abort() may have requested revert of already-applied
	// per-tool-call work; honour it before flipping the bit every parked and
	// activation-body inverse reads.
	if !f.aborting {
		f.committed = true
	}
	// Dispose the parked provide-method witnessed inverses HERE, now that the
	// commit-vs-abort bit is settled (the go mirror of Frame.drain disposing
	// `_deferred_transactional`): on a commit each discharges (mutation
	// persists, witness GC'd), on an abort each replays (reverts). They are not
	// stc-go disposers, so this is their sole disposal — no double-free with the
	// fiber's own unwind. commit() is the LAST-registered inverse, hence stc-go
	// runs it FIRST on unwind, so this is ordered before any body inverse runs.
	//
	// item 369: replay in reverse INVOCATION order (LIFO), NOT registration
	// order. `deferred` is appended newest-last as each provide-method fires
	// (registerMethodWitnessed), so it must be drained newest-FIRST — exactly
	// like the activation-body path, where stc-go unwinds its disposer stack
	// LIFO. On a COMMIT order is immaterial (every entry no-op discharges); on
	// an ABORT two inverses whose paths OVERLAP must undo newest-first or a FIFO
	// replay leaves residue or DESTROYS pre-session data (every stdlib/fs.rvl
	// inverse is idempotent-and-total, so the oldest inverse runs first, no-ops,
	// and the newer one undoes into the hole — G7, 243 §2). Mirrors the py/ts
	// runtimes.
	f.mu.Lock()
	deferred := f.deferred
	f.deferred = nil
	f.mu.Unlock()
	for i := len(deferred) - 1; i >= 0; i-- {
		_ = deferred[i]()
	}
}'''

_METHOD_WITNESSED_NEWFRAME_BASE = '''func newRevlFrame() *RevlFrame {
	return &RevlFrame{}
}'''

_METHOD_WITNESSED_NEWFRAME_EXT = '''// item 318: a package-level registry of every activation frame created, the go
// mirror of the py reference tier's `_frame_for_ctx` — the seam a session/test
// reaches a live frame through to Abort() it before unload (item 245's reject
// UX will drive this in production; the H1 exec test drives it directly).
var (
	_revlFrameRegMu sync.Mutex
	_revlFrameReg   []*RevlFrame
)

func newRevlFrame() *RevlFrame {
	f := &RevlFrame{}
	_revlFrameRegMu.Lock()
	_revlFrameReg = append(_revlFrameReg, f)
	_revlFrameRegMu.Unlock()
	return f
}

// RevlFrames returns a snapshot of every activation frame created since the
// last RevlResetFrames — the seam for reaching a live frame to Abort it.
func RevlFrames() []*RevlFrame {
	_revlFrameRegMu.Lock()
	defer _revlFrameRegMu.Unlock()
	out := make([]*RevlFrame, len(_revlFrameReg))
	copy(out, _revlFrameReg)
	return out
}

// RevlResetFrames clears the frame registry (call between scenarios, like
// HostReset), so a test can find its own activation's sole frame.
func RevlResetFrames() {
	_revlFrameRegMu.Lock()
	_revlFrameReg = nil
	_revlFrameRegMu.Unlock()
}

// Abort marks this activation as ABORTING (item 318, the go mirror of
// Frame.abort): its next teardown replays every parked per-tool-call witnessed
// inverse instead of committing it. Idempotent; a plain unload never calls it,
// so a commit stays a commit.
func (f *RevlFrame) Abort() {
	f.aborting = true
}

// registerMethodWitnessed parks one provide-method witnessed inverse (item
// 318): a per-tool-call mutation whose rollback must outlive the method call
// and survive until the component/session commits or aborts. It is NOT a
// stc-go disposer (see commit() for why); commit() disposes it once the
// commit-vs-abort bit is settled.
func (f *RevlFrame) registerMethodWitnessed(run func() error) {
	f.mu.Lock()
	f.deferred = append(f.deferred, run)
	f.mu.Unlock()
}

// registerMethodCompensation parks one provide-method `emit ... compensate ...`
// offset (the item-247 method-body remainder): the compensation analog of
// registerMethodWitnessed, and the method-body analog of the activation-body
// `emit ... compensate ...` (item 247). A method body runs AFTER activation, so
// the offset must outlive the method call and is owed ONLY on an abort, never on
// a clean commit (the emission it offsets was the deliverable). It is NOT a
// stc-go disposer (see commit() for the disposal-ordering hazard); commit()
// disposes the parked closure once the commit-vs-abort bit is settled. On a
// COMMIT the closure discharges (never runs). On an ABORT it hands the offset to
// `enqueue`, so runCompensationPhase (registered first, hence run LAST on the
// unwind) fires it in Phase 2 — after every bracket/transactional/method-
// witnessed inverse in this activation has completed, guarded and residue-
// collected. `key`/`method` are the offsetting call's descriptor for the WAL and
// residue, captured here at registration (the "no data hazard" rule).
func (f *RevlFrame) registerMethodCompensation(key, method string, run func() error) {
	f.mu.Lock()
	f.deferred = append(f.deferred, func() error {
		if f.committed {
			return nil // discharge — the emission was the deliverable
		}
		f.enqueue(key, method, run) // abort: defer to Phase 2
		return nil
	})
	f.mu.Unlock()
}'''


# item 322 Slice 1: the go host recording channel. A durable, fsync'd JSON-Lines
# WAL sink whose records the tier-agnostic recovery core (src/revl/wal.py +
# src/revl/recovery.py) reads back to roll a crashed session back. Self-contained
# (os + encoding/json + sync, all already or additionally imported in record
# mode); emitted only when `record=True`, so a non-recording program never
# carries it and stays byte-identical. Opened from the REVL_WAL env var at
# process start; if that is unset the sink is nil and every record call is a
# no-op, so a record-mode binary run without REVL_WAL behaves exactly as a
# non-recording one. The record shapes match the py writer (backends/python/
# replay.py) field-for-field: `discharge-descriptor` (the re-issuable named call
# for one transactional inverse), `discharge` (the commit-path proof recover
# skips), and the terminal `activation-complete` marker.
_RECORD_PREAMBLE = '''// ---- durable WAL recording sink (item 322 Slice 1, the go host recording channel) ----

const revlWALGuarantee = "the WAL records each committed effect's step identity, boundary " +
	"classification and inverse DESCRIPTOR (not its closure). On restart, " +
	"recovery runs the reconstructible boundary inverses newest-first (LIFO); " +
	"in-process inverses are moot (their captured memory died with the " +
	"process) and closure-only boundary inverses are reported as residue, " +
	"never silently claimed to have run."

// revlWAL is the process's durable append-only log. One line per record, JSON,
// flushed + fsync'd before the call that wrote it returns — the write-ahead
// discipline the py tier uses, so a record a caller saw acknowledged is on disk
// before the effect it describes is allowed to matter. A failed write or fsync
// is fatal (issue #2345): the process stops instead of running on with a record
// that never became durable. REVL_WAL_ALLOW_UNSYNCED=1 is the explicit opt-out
// for a target that cannot fsync; it is stamped into the log itself.
type revlWAL struct {
	mu       sync.Mutex
	f        *os.File
	seq      int
	seqs     []int
	unsynced bool
}

var revlWALSink *revlWAL

// revlWALOpen wires the sink to REVL_WAL (unset -> no-op recording) and stamps
// the header. Called once from this package's init.
func revlWALOpen() {
	path := os.Getenv("REVL_WAL")
	if path == "" {
		return
	}
	f, err := os.OpenFile(path, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		panic("revl: cannot open the write-ahead log REVL_WAL: " + err.Error())
	}
	unsynced := os.Getenv("REVL_WAL_ALLOW_UNSYNCED") == "1"
	revlWALSink = &revlWAL{f: f, unsynced: unsynced}
	header := map[string]any{
		"record": "header", "walVersion": 1, "generation": 1,
		"guarantee": revlWALGuarantee,
	}
	if unsynced {
		os.Stderr.WriteString("warning: REVL_WAL_ALLOW_UNSYNCED=1 disables the WAL fsync guarantee\\n")
		header["durability"] = "unsynced-opt-out"
	}
	revlWALSink.write(header)
	if unsynced {
		revlWALSink.write(map[string]any{"record": "durability-opt-out", "fromSeq": 0})
	}
}

func init() { revlWALOpen() }

// write appends one record and fsyncs it. Any failure panics: a record the
// caller cannot be sure is on disk must stop the run before the next effect,
// never pass silently. Only the visible REVL_WAL_ALLOW_UNSYNCED opt-out lets a
// failed fsync through.
func (w *revlWAL) write(rec map[string]any) {
	line, err := json.Marshal(rec)
	if err != nil {
		panic("revl: write-ahead log record could not be encoded: " + err.Error())
	}
	start := int64(-1)
	if info, err := w.f.Stat(); err == nil {
		start = info.Size()
	}
	if _, err := w.f.Write(append(line, '\\n')); err != nil {
		w.cut(start)
		panic("revl: write-ahead log write failed: " + err.Error())
	}
	if err := w.f.Sync(); err != nil && !w.unsynced {
		w.cut(start)
		panic("revl: write-ahead log fsync failed: " + err.Error())
	}
}

// cut drops a record whose write or fsync failed (issue #2345), as the py
// WriteAheadLog and the wasm drain do, so recovery reads it as absent, then
// fsyncs the cut so a power loss cannot bring it back. Best effort: the
// caller panics either way, and on a target that refused the record's fsync
// this fsync fails too.
func (w *revlWAL) cut(start int64) {
	if start < 0 {
		return
	}
	if err := w.f.Truncate(start); err != nil {
		return
	}
	_ = w.f.Sync()
}

// revlRecordTransactional appends the discharge-descriptor for one witnessed
// transactional inverse: the re-issuable named call {receiver, method, args}
// recover replays LIFO to undo the mutation, plus the forward `origin` it
// reverses. Fsync'd before it returns, so a crash after this call still leaves
// the inverse re-issuable from the log alone.
func revlRecordTransactional(receiver, method string, args []string) {
	if revlWALSink == nil {
		return
	}
	w := revlWALSink
	w.mu.Lock()
	defer w.mu.Unlock()
	seq := w.seq
	w.seq++
	w.seqs = append(w.seqs, seq)
	ia := make([]any, len(args))
	for i, a := range args {
		ia[i] = a
	}
	call := map[string]any{"receiver": receiver, "method": method, "args": ia}
	w.write(map[string]any{
		"record": "discharge-descriptor", "seq": seq, "entry": "transactional",
		"call": call, "origin": call, "witness": nil, "idempotency": nil,
	})
}

// revlRecordEmissionStart journals one host-extern emission BEFORE its body
// runs (issue #2345), the record the py tier writes for the same crossing
// (backends/python/replay.py, Timeline.record_emission): an `effect` of kind
// `emission`, one-way, no inverse. It is fsync'd before it returns and a failed
// fsync panics, so the host body never runs unless its start record is on disk.
// Returns the record's seq, or -1 when REVL_WAL is unset.
func revlRecordEmissionStart(key, method, service string) int {
	if revlWALSink == nil {
		return -1
	}
	label := key
	if method != key {
		label = key + "." + method
	}
	var svc any
	if service != "" {
		svc = service
	}
	w := revlWALSink
	w.mu.Lock()
	defer w.mu.Unlock()
	seq := w.seq
	w.seq++
	w.write(map[string]any{
		"record": "effect", "seq": seq, "component": nil, "stepIndex": nil,
		"kind": "emission", "label": label, "site": nil, "source": nil,
		"origin": map[string]any{},
		"boundary": map[string]any{
			"class": "emission", "referent": "process-crossing", "compensated": false,
			"detail": map[string]any{"key": key, "method": method, "service": svc, "args": []any{}},
		},
		"inverse": map[string]any{
			"reconstructible": false,
			"reason":          "an emission is a one-way crossing; it has no inverse",
		},
	})
	return seq
}

// revlRecordEmissionOutcome settles a journalled emission once its body
// returned (`emission-complete`), the record the py tier writes after the call.
// A body that panics is settled as `emission-failed` instead
// (revlEmissionFailedUnless); either way recover reports it as unresolved.
func revlRecordEmissionOutcome(seq int, outcome string) {
	revlWriteEmissionOutcome(seq, map[string]any{"record": outcome, "seq": seq})
}

func revlWriteEmissionOutcome(seq int, record map[string]any) {
	if revlWALSink == nil || seq < 0 {
		return
	}
	w := revlWALSink
	w.mu.Lock()
	defer w.mu.Unlock()
	w.write(record)
}

// revlEmissionFailedUnless is deferred right after the start record: when the
// body panicked (ok still false) it writes `emission-failed`, as the py tier's
// _call_within does, and the panic carries on. Only the error type is kept:
// this tier has no redaction funnel for a panic message.
func revlEmissionFailedUnless(seq int, ok *bool) {
	if *ok {
		return
	}
	revlWriteEmissionOutcome(seq, map[string]any{
		"record": "emission-failed", "seq": seq,
		"error": map[string]any{"type": "panic"},
	})
}

// revlJournalEmission journals one emission made through a required service
// (the py tier's _ServiceProxy path): durable start record, then the call,
// then its outcome.
func revlJournalEmission(key, method, service string, body func()) {
	seq := revlRecordEmissionStart(key, method, service)
	ok := false
	defer revlEmissionFailedUnless(seq, &ok)
	body()
	ok = true
	revlRecordEmissionOutcome(seq, "emission-complete")
}

// revlRecordDischarge writes the commit-path proof that every recorded
// transactional seq COMMITTED, so recover SKIPS it — a committed transaction is
// never rolled back. Called on a clean unload, never on a crash.
func revlRecordDischarge() {
	if revlWALSink == nil {
		return
	}
	w := revlWALSink
	w.mu.Lock()
	defer w.mu.Unlock()
	ia := make([]any, len(w.seqs))
	for i, s := range w.seqs {
		ia[i] = s
	}
	w.write(map[string]any{"record": "discharge", "discharged": ia})
}

// revlRecordActivationComplete stamps the terminal marker: its presence is the
// whole roll-forward decision, its absence (a crash) is roll-back. Written only
// after a clean unload.
func revlRecordActivationComplete() {
	if revlWALSink == nil {
		return
	}
	w := revlWALSink
	w.mu.Lock()
	defer w.mu.Unlock()
	w.write(map[string]any{"record": "activation-complete", "generation": 1, "components": []any{}})
}
'''


def _teardown_preamble(method_witnessed: bool) -> str:
    """The teardown accumulator preamble. Byte-identical to the base
    `_TEARDOWN_PREAMBLE` unless a provide-method registers a witnessed effect,
    in which case the frame gains the item-318 deferred/abort state (see the
    injection constants above)."""
    if not method_witnessed:
        return _TEARDOWN_PREAMBLE
    s = _TEARDOWN_PREAMBLE
    for base, ext in (
        (_METHOD_WITNESSED_STRUCT_BASE, _METHOD_WITNESSED_STRUCT_EXT),
        (_METHOD_WITNESSED_COMMIT_BASE, _METHOD_WITNESSED_COMMIT_EXT),
        (_METHOD_WITNESSED_NEWFRAME_BASE, _METHOD_WITNESSED_NEWFRAME_EXT),
    ):
        if base not in s:
            raise EmitError(
                "item 318: teardown preamble drifted — cannot inject the "
                "method-witnessed extension (base fragment not found)")
        s = s.replace(base, ext, 1)
    return s


# The clock coeffect + timer scheduler (item 57), the go mirror of
# backends/python/runtime.py's Clock/TimerHandle — deterministic tick-for-tick.
# Time advances only when RevlClockAdvance is called; a firing is a step in the
# timeline, never a wall-clock race, so replay is reproducible. Arming records
# `timer#N.schedule` and takes a live-resource slot (revlHostAcquire); cancel /
# a spent `after` records `timer#N.cancel` and returns the slot — so a leaked
# `every` timer surfaces through the same R1 residue accounting a leaked Pool
# does. Emitted only when a component body carries a `timer` step.
_TIMER_PREAMBLE = '''// ---- clock coeffect + timer scheduler (item 57, docs/time-coeffect.md) --
// The go mirror of backends/python/runtime.py's Clock/TimerHandle: time moves
// only on RevlClockAdvance, firing due timers earliest-first (ties by arm
// order) and re-arming `every` across the span — deterministic for replay.

type RevlTimer struct {
	serial     int
	mode       string // "every" | "after"
	intervalMs int64
	body       func()
	state      string // "live" | "cancelled" | "done"
	nextAt     int64
	fired      int
}

func (t *RevlTimer) tag() string { return fmt.Sprintf("timer#%d", t.serial) }

// Cancel is the schedule's inverse — idempotent, and a no-op once the timer is
// spent (a fired `after`). Running it on teardown proves the schedule leaves no
// residue: it returns the live-resource slot arming took. The clock holds a
// timer only while it is live (issue #3412): cancelling releases it and drops
// its body.
func (t *RevlTimer) Cancel() bool {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	if t.state != "live" {
		return false
	}
	t.state = "cancelled"
	revlClockRelease(t)
	hostRecord(t.tag() + ".cancel")
	revlHostRelease()
	return true
}

// RevlClockFiringsCap is how many of the most recent firings RevlClockFirings
// keeps (issue #3412, the python/ts FIRINGS_CAP). The log is a test aid; a host
// that runs for hours never reads it.
const RevlClockFiringsCap = 1024

var (
	_revlClockMu      sync.Mutex
	_revlClockNow     int64
	_revlClockSerial  int
	_revlClockTimers  []*RevlTimer // live timers only, arm order
	_revlClockFirings [][2]int64   // (timer serial, fired-at ms) in fire order
)

// revlClockRelease takes a spent timer out of the clock and drops its body, so
// advance never scans a dead timer and a swapped-out generation is not kept
// alive through it. The caller holds _revlClockMu.
func revlClockRelease(t *RevlTimer) {
	for i, u := range _revlClockTimers {
		if u == t {
			copy(_revlClockTimers[i:], _revlClockTimers[i+1:])
			_revlClockTimers[len(_revlClockTimers)-1] = nil
			_revlClockTimers = _revlClockTimers[:len(_revlClockTimers)-1]
			break
		}
	}
	t.body = nil
}

func revlSchedule(mode string, intervalMs int64, body func()) *RevlTimer {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	_revlClockSerial++
	t := &RevlTimer{
		serial: _revlClockSerial, mode: mode, intervalMs: intervalMs,
		body: body, state: "live", nextAt: _revlClockNow + intervalMs,
	}
	_revlClockTimers = append(_revlClockTimers, t)
	hostRecord(fmt.Sprintf("%s.schedule %s %dms", t.tag(), mode, intervalMs))
	revlHostAcquire()
	return t
}

// revlScheduleEvery arms a periodic timer against the clock coeffect (`every`).
func revlScheduleEvery(intervalMs int64, body func()) *RevlTimer {
	return revlSchedule("every", intervalMs, body)
}

// revlScheduleAfter arms a one-shot delayed timer against the clock (`after`).
func revlScheduleAfter(intervalMs int64, body func()) *RevlTimer {
	return revlSchedule("after", intervalMs, body)
}

// RevlClockAdvance advances logical time by ms, firing every timer that comes
// due — earliest first, ties broken by arm order — and re-arming `every` timers
// across the whole span. Returns the number of firings.
func RevlClockAdvance(ms int64) int {
	_revlClockMu.Lock()
	target := _revlClockNow + ms
	count := 0
	for {
		var due *RevlTimer
		for _, t := range _revlClockTimers {
			if t.nextAt > target {
				continue
			}
			if due == nil || t.nextAt < due.nextAt ||
				(t.nextAt == due.nextAt && t.serial < due.serial) {
				due = t
			}
		}
		if due == nil {
			break
		}
		_revlClockNow = due.nextAt
		if due.mode == "every" {
			due.nextAt += due.intervalMs
		}
		due.fired++
		if len(_revlClockFirings) == RevlClockFiringsCap {
			copy(_revlClockFirings, _revlClockFirings[1:])
			_revlClockFirings = _revlClockFirings[:RevlClockFiringsCap-1]
		}
		_revlClockFirings = append(_revlClockFirings,
			[2]int64{int64(due.serial), _revlClockNow})
		hostRecord(fmt.Sprintf("%s.fire #%d at %dms", due.tag(), due.fired, _revlClockNow))
		body := due.body
		_revlClockMu.Unlock()
		body() // run the firing body without the clock lock (scope: emissions)
		_revlClockMu.Lock()
		if due.mode == "after" {
			// a one-shot is spent once it fires; release it from the clock and
			// through the same `cancel` verb so the residue trace stays
			// balanced and teardown's own Cancel() is a clean no-op.
			due.state = "done"
			revlClockRelease(due)
			hostRecord(due.tag() + ".cancel")
			revlHostRelease()
		}
		count++
	}
	_revlClockNow = target
	_revlClockMu.Unlock()
	return count
}

// RevlClockNow is the current logical time in ms.
func RevlClockNow() int64 {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	return _revlClockNow
}

// RevlClockPending counts live timers — a teardown that abandons one leaves
// this > 0 (the countable no-orphaned-interval proof).
func RevlClockPending() int {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	return len(_revlClockTimers)
}

// RevlClockNextDue is the milliseconds from now until the earliest live timer
// is due, and false with no live timer. A host pumping RevlClockAdvance from a
// real monotonic source sleeps this long, then advances by it.
func RevlClockNextDue() (int64, bool) {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	if len(_revlClockTimers) == 0 {
		return 0, false
	}
	at := _revlClockTimers[0].nextAt
	for _, t := range _revlClockTimers[1:] {
		if t.nextAt < at {
			at = t.nextAt
		}
	}
	return at - _revlClockNow, true
}

// RevlClockFirings is the recorded firing log: (timer serial, fired-at ms), the
// most recent RevlClockFiringsCap firings only.
func RevlClockFirings() [][2]int64 {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	out := make([][2]int64, len(_revlClockFirings))
	copy(out, _revlClockFirings)
	return out
}

// RevlClockReset returns the clock to time zero with no timers (call between
// scenarios, like HostReset).
func RevlClockReset() {
	_revlClockMu.Lock()
	defer _revlClockMu.Unlock()
	_revlClockNow = 0
	_revlClockSerial = 0
	_revlClockTimers = nil
	_revlClockFirings = nil
}
'''


# ---- Stream[T] on the blocking tier (item 130 Slice 3) --------------------
#
# docs/design/130-stream-reactive-types.md §4.6, the go row: this tier ERASES
# the async color. `next` is a `select` on the item channel and the CANCEL
# channel; `close` closes the cancel channel. That is the whole reason the
# blocking tiers are their own slice — the select is what makes the bracket
# inverse reachable off the teardown goroutine (§9 Part A), so a `next` parked
# on a provider that never emits cannot make teardown deadlock behind it.
#
# The two guarantees this preamble is accountable for, and where they live:
#
#   * cancellation-first `next` (§9 Part A) — `Subscription.Next` probes the
#     cancel channel BEFORE the buffer, then parks in the three-case select
#     whose cancel case `Close` closes. `Close` is synchronous and never waits
#     for the park to drain.
#   * a terminal always reaches an outstanding `next` (§9 Part B) — a provider
#     `Close`/`Fault` delivers `Closed`/`Faulted` to every live subscription,
#     and `merge` counts its upstreams so a fan-in whose last source closes
#     still delivers `Closed` rather than stranding the consumer.
#
# Emitted only for a document that reaches a stream (`_COMP_NEEDS_STREAM`), so
# every stream-free program on this tier stays byte-identical (exit test §10.9).
_STREAM_PREAMBLE = '''// ---- Stream[T] reactive host (item 130, docs/design/130-stream-reactive-types.md)
// The blocking-tier lowering: `next` is a cancel-channel select, `close` closes
// the cancel channel. Unloading the subscription owner runs `Close` (the bracket
// inverse), which resolves a parked `Next` as the `Closed` terminal — the core
// guarantee, delivered by the same LIFO teardown any bracket rides.

// streamClosedT is the `Closed` terminal — a VALUE, mirroring the py reference
// tier's STREAM_CLOSED sentinel. A `Faulted` terminal is an error instead, so
// the two outcomes cannot be confused at a call site.
type streamClosedT struct{}

// StreamClosed is the singleton `Closed` terminal value.
var StreamClosed any = streamClosedT{}

// IsStreamClosed reports whether a `Next` result is the Closed terminal.
func IsStreamClosed(v any) bool { _, ok := v.(streamClosedT); return ok }

// StreamBufferCapacity is the bounded buffer every subscription gets: there are
// no unbounded buffers (design §4.4). Overflow under the default `error` policy
// is a `Faulted(overflow)` terminal — deterministic, never a silent drop.
const StreamBufferCapacity = 8

var (
	_revlStreamMu   sync.Mutex
	_revlStreams    []*Stream
	_revlStreamSubs []*Subscription
)

// Stream is the PROVIDER side: a source (`Stream.source()`) or the derived
// stream behind `subscribe merge(a, b)`. Both are the same object, so a merged
// stream is itself a terminal-delivering provider another `merge` can take.
type Stream struct {
	mu          sync.Mutex
	kind        string // "source" | "merge" | "stage"
	stage       string // "" | "map" | "filter" | "take" (a combinator link)
	mapFn       func(string) string
	predFn      func(string) bool
	remaining   int       // items a `take(n)` link still forwards
	subs        []*Subscription
	down        []*Stream // derived streams fed by this one
	up          []*Stream // sources feeding this derived stream
	pending     int       // upstream sources not yet terminal (derived only)
	state       string    // "open" | "closed" | "faulted"
	faultReason string
	released    bool
	// §4.5's last-n backlog: `replayCap` is the DECLARED `replay(<n>)`, 0 for
	// the default of no backlog, and `backlog` holds the newest `replayCap`
	// emitted items, oldest first. `emitMu` serialises an emission against a
	// late subscriber's replay on a DECLARED provider only, so a live item can
	// never overtake the backlog; an undeclared provider never takes it.
	replayCap int
	backlog   []string
	emitMu    sync.Mutex
}

// StreamSource opens a provider. It takes a live-resource slot; `Close`
// returns it, so a source that outlives its owner shows up as residue.
//
// `replay` is VARIADIC so an undeclared source emits the exact zero-argument
// call it always has; at most one is ever passed, by the emitter, and it is the
// provider's §4.5 `replay(<n>)` declaration: how many items it holds for a
// consumer that subscribes later.
func StreamSource(replay ...int) *Stream {
	s := &Stream{kind: "source", state: "open"}
	if len(replay) > 0 {
		s.replayCap = replay[0]
	}
	_revlStreamMu.Lock()
	_revlStreams = append(_revlStreams, s)
	_revlStreamMu.Unlock()
	hostRecord("stream.source open")
	revlHostAcquire()
	return s
}

// StreamMerge is the fan-in behind `subscribe merge(a, b)` (design §1). The
// merged stream is NOT a bracket of its own: it is DERIVED, owned by the
// subscription opened on it, so multi-source teardown rides the ONE bracket the
// `subscribe` registers. The subscription's Close closes the merge; closing the
// merge detaches it from both sources; each source is left to its own bracket.
// One LIFO stack, no orphaned fan-in, and no source left feeding — or holding a
// reference to — a merged stream whose owner is gone.
func StreamMerge(a *Stream, b *Stream) *Stream {
	m := &Stream{kind: "merge", state: "open", pending: 2, up: []*Stream{a, b}}
	_revlStreamMu.Lock()
	_revlStreams = append(_revlStreams, m)
	_revlStreamMu.Unlock()
	hostRecord("stream.merge open")
	revlHostAcquire()
	a.attachDown(m)
	b.attachDown(m)
	return m
}

// streamStage opens one link of a derived-stream combinator chain — `map(f)`,
// `filter(p)` or `take(n)` (design §1, Slice 2). A link is BOTH a subscriber of
// its upstream and an upstream of the next link, so a chain is
// `Stream -> stage -> … -> Subscription` and neither the provider nor the
// subscription needs to know the chain is there.
//
// A link is DERIVED — owned by the subscription below it, never a bracket of its
// own — so `sub.Close()` unwinds the whole chain down to (but not including) the
// provider, which is left to its OWN bracket. That is what keeps teardown one
// LIFO stack. The transforms are G6-pure (rule 3.5), enforced at admission, so a
// link never introduces an effect, a suspension or a failure path of its own.
func streamStage(up *Stream, kind string) *Stream {
	s := &Stream{kind: "stage", stage: kind, state: "open", pending: 1,
		up: []*Stream{up}}
	_revlStreamMu.Lock()
	_revlStreams = append(_revlStreams, s)
	_revlStreamMu.Unlock()
	hostRecord("stream.stage " + kind)
	revlHostAcquire()
	up.attachDown(s)
	return s
}

// StreamMap is `map(f)`: every item is transformed by a pure arrow.
func StreamMap(up *Stream, f func(string) string) *Stream {
	s := streamStage(up, "map")
	s.mu.Lock()
	s.mapFn = f
	s.mu.Unlock()
	return s
}

// StreamFilter is `filter(p)`: an item the predicate rejects is not forwarded.
// A rejection is NOT backpressure — the provider's emit succeeded, this derived
// stream simply has nothing to carry — so the link still reports acceptance.
func StreamFilter(up *Stream, p func(string) bool) *Stream {
	s := streamStage(up, "filter")
	s.mu.Lock()
	s.predFn = p
	s.mu.Unlock()
	return s
}

// StreamTake is `take(n)`: the derived stream ends with a `Closed` TERMINAL
// after n ACCEPTED items (never silence, §4.3), and detaches from its upstream
// so the provider stops feeding it.
func StreamTake(up *Stream, n int) *Stream {
	s := streamStage(up, "take")
	s.mu.Lock()
	s.remaining = n
	s.mu.Unlock()
	return s
}

func (s *Stream) attachDown(m *Stream) {
	s.mu.Lock()
	if s.state != "open" {
		state, reason := s.state, s.faultReason
		s.mu.Unlock()
		m.upstreamTerminal(state, reason)
		return
	}
	s.down = append(s.down, m)
	s.mu.Unlock()
}

func (s *Stream) detachDown(m *Stream) {
	s.mu.Lock()
	for i, d := range s.down {
		if d == m {
			s.down = append(s.down[:i], s.down[i+1:]...)
			break
		}
	}
	s.mu.Unlock()
}

func (s *Stream) detach(sub *Subscription) {
	s.mu.Lock()
	for i, x := range s.subs {
		if x == sub {
			s.subs = append(s.subs[:i], s.subs[i+1:]...)
			break
		}
	}
	s.mu.Unlock()
}

// Emit delivers one item to the single consumer (and into any merged stream fed
// by this provider). A no-op once terminal.
//
// The return is downstream ACCEPTANCE, not merely "the provider was open": a
// `block` pause or an `error` overflow below reaches the provider through this
// value rather than being swallowed, which is what makes `block` backpressure
// (§4.4) observable at all. The trace says which it was — `stream.emit <item>`
// on acceptance, `stream.emit <item> refused` otherwise — so a refusal is never
// silent, and the line matches the py reference and ts tiers byte for byte.
func (s *Stream) Emit(item string) bool {
	if s.replayCap > 0 {
		s.emitMu.Lock()
		defer s.emitMu.Unlock()
	}
	s.mu.Lock()
	open := s.state == "open"
	if open && s.replayCap > 0 {
		// §4.5: the declared backlog is recorded BEFORE delivery and whether
		// or not anyone is listening, since a consumer that subscribes LATER
		// is the case replay exists for (the py reference's `_hold`).
		s.backlog = append(s.backlog, item)
		if len(s.backlog) > s.replayCap {
			s.backlog = s.backlog[len(s.backlog)-s.replayCap:]
		}
	}
	s.mu.Unlock()
	if !open {
		return false
	}
	accepted := s.forward(item)
	if accepted {
		hostRecord("stream.emit " + item)
	} else {
		hostRecord("stream.emit " + item + " refused")
	}
	return accepted
}

// forward carries one item to this stream's consumer and into any derived stream
// fed by it, applying this link's combinator first when it is one.
//
// It answers downstream ACCEPTANCE, exactly as the py reference does: an `error`
// overflow anywhere below reaches the provider through the chain rather than
// being swallowed by a link, which is also what `take(n)` counts — an item the
// consumer never accepted does not spend the budget.
func (s *Stream) forward(item string) bool {
	s.mu.Lock()
	if s.state != "open" {
		s.mu.Unlock()
		return false
	}
	stage, mapFn, predFn := s.stage, s.mapFn, s.predFn
	// `take(n)` RESERVES its slot under the lock and refunds it if the delivery
	// is refused, rather than reading the budget here and decrementing it after
	// the forward. Two concurrent emits could otherwise both observe
	// `remaining == 1` and deliver n+1 items — a divergence from the py
	// reference (single-threaded, so it cannot have the race) that would only
	// show under load.
	reserved, last := false, false
	if stage == "take" {
		if s.remaining <= 0 {
			s.mu.Unlock()
			return false
		}
		s.remaining--
		reserved = true
		last = s.remaining == 0
	}
	subs := append([]*Subscription(nil), s.subs...)
	downs := append([]*Stream(nil), s.down...)
	ups := append([]*Stream(nil), s.up...)
	s.mu.Unlock()
	switch stage {
	case "map":
		item = mapFn(item)
	case "filter":
		if !predFn(item) {
			// a predicate rejection is not backpressure: the provider's emit
			// succeeded, this derived stream simply has nothing to forward.
			return true
		}
	}
	accepted := true
	for _, sub := range subs {
		if !sub.deliver(item) {
			accepted = false
		}
	}
	for _, d := range downs {
		if !d.forward(item) {
			accepted = false
		}
	}
	if reserved {
		if !accepted {
			// refused downstream: the item never landed, so it does not spend
			// the budget (the py reference decrements only on acceptance).
			s.mu.Lock()
			s.remaining++
			s.mu.Unlock()
		} else if last {
			// `take(n)` is exhausted: the derived stream ends with a `Closed`
			// TERMINAL pushed downstream (never silence, §4.3), and this link
			// detaches from its upstream so the provider stops feeding it. The
			// link itself stays live until the subscription's bracket inverse
			// closes it, so the chain still unwinds as one LIFO stack.
			hostRecord("stream.take exhausted")
			for _, u := range ups {
				u.detachDown(s)
			}
			for _, sub := range subs {
				sub.terminate("closed", "")
			}
			for _, d := range downs {
				d.upstreamTerminal("closed", "")
			}
		}
	}
	return accepted
}

// Close is the provider's terminal-delivering inverse (§9 Part B) and, for a
// merged stream, its detach from both upstreams. Idempotent, and the
// live-resource slot is released exactly once — so a provider that FAULTED and
// is then unloaded still leaves no residue.
func (s *Stream) Close() bool {
	s.mu.Lock()
	first := s.state == "open"
	if first {
		s.state = "closed"
	}
	release := !s.released
	s.released = true
	kind, stage := s.kind, s.stage
	subs := append([]*Subscription(nil), s.subs...)
	downs := append([]*Stream(nil), s.down...)
	ups := append([]*Stream(nil), s.up...)
	s.up = nil
	s.mu.Unlock()
	if first {
		for _, sub := range subs {
			sub.terminate("closed", "")
		}
		for _, d := range downs {
			d.upstreamTerminal("closed", "")
		}
	}
	// A merged stream leaves its upstreams on the way out. A DERIVED upstream
	// (a nested `merge`) is owned by this one, so it closes with it; a plain
	// source is left to its own bracket.
	for _, u := range ups {
		u.detachDown(s)
		if u.kind != "source" {
			u.Close()
		}
	}
	if release {
		if kind == "stage" {
			hostRecord("stream.stage close " + stage)
		} else {
			hostRecord("stream." + kind + " close")
		}
		revlHostRelease()
	}
	return first
}

// Fault is a provider abort: every outstanding `Next` resolves to `Faulted`,
// never a silent pending (design §4.3). It does not release the slot — the
// bracket inverse `Close` still runs on teardown and releases it there.
func (s *Stream) Fault(reason string) bool {
	s.mu.Lock()
	if s.state != "open" {
		s.mu.Unlock()
		return false
	}
	s.state = "faulted"
	s.faultReason = reason
	subs := append([]*Subscription(nil), s.subs...)
	downs := append([]*Stream(nil), s.down...)
	s.mu.Unlock()
	hostRecord("stream." + s.kind + " fault " + reason)
	for _, sub := range subs {
		sub.terminate("faulted", reason)
	}
	for _, d := range downs {
		d.upstreamTerminal("faulted", reason)
	}
	return true
}

// upstreamTerminal is how a merged stream learns one of its sources is done.
// A FAULT propagates at once (no silent loss). An orderly CLOSE only counts
// down: the fan-in stays live while any source is, so one source's death never
// strands a consumer the other source can still feed — and when the LAST source
// closes, the merged stream delivers its own `Closed`, so a parked `Next` is
// terminated rather than left waiting on a dead fan-in.
func (m *Stream) upstreamTerminal(kind string, reason string) {
	m.mu.Lock()
	if m.state != "open" {
		m.mu.Unlock()
		return
	}
	if kind == "faulted" {
		m.state = "faulted"
		m.faultReason = reason
	} else {
		m.pending--
		if m.pending > 0 {
			m.mu.Unlock()
			return
		}
		m.state = "closed"
		kind = "closed"
	}
	subs := append([]*Subscription(nil), m.subs...)
	downs := append([]*Stream(nil), m.down...)
	m.mu.Unlock()
	for _, sub := range subs {
		sub.terminate(kind, reason)
	}
	for _, d := range downs {
		d.upstreamTerminal(kind, reason)
	}
}

// Subscription is the CONSUMER side: a single-consumer acquisition whose
// inverse is `Close`. `items` is the bounded buffer, `cancel` is the cancel
// channel teardown closes, `term` carries a provider terminal.
type Subscription struct {
	src    *Stream
	policy string
	items  chan string
	cancel chan struct{}
	term   chan struct{}
	mu     sync.Mutex
	kind   string // "" | "closed" | "faulted"
	reason string
	closed bool
	termed bool
	// `block`-policy backpressure (§4.4): `paused` IS the design's `Paused`
	// state index. With no declared window the resume is EAGER — it happens at
	// the `Next` that makes room — which is exactly what the py reference does
	// when `drain_ms` is None.
	paused bool
	// §8's drain WINDOW (`policy block drain <t>`): `drainMs` is the window in
	// milliseconds, 0 for the eager resume above. A windowed subscription does
	// NOT resume when the consumer drains — it resumes when the clock coeffect
	// steps the timeline past the window — so the window is what the provider
	// waits on, not the buffer. `drainCancel` is the armed window's inverse,
	// nil while none is armed.
	drainMs     int64
	drainCancel func() bool
}

// streamArmDrain arms one drain window against the clock coeffect and returns
// its inverse. Installed by the drain-window preamble, which the emitter pulls
// in — together with the scheduler itself — only for a document that declares a
// `drain`. It stays nil in every window-free stream program, where no window is
// ever armed and this is never called, which is what keeps such a program's
// emitted module free of a timer scheduler it does not use.
var streamArmDrain func(ms int64, body func()) func() bool

// StreamSubscribe opens the single-consumer subscription a `subscribe` bracket
// binds. `capacity` is the declared `buffer` (0 = the default); every buffer is
// BOUNDED either way, since there are no unbounded buffers (design §4.4).
// Subscribing to an already-terminal provider terminates immediately, so the
// first `Next` cannot park on a provider that is already gone.
//
// `drainMs` is VARIADIC so a subscription with no §8 window emits — and calls —
// the exact three-argument form it always has; at most one is ever passed, by
// the emitter, and it is the declared window in milliseconds.
func StreamSubscribe(src *Stream, policy string, capacity int,
	drainMs ...int64) *Subscription {
	if capacity <= 0 {
		capacity = StreamBufferCapacity
	}
	window := int64(0)
	if len(drainMs) > 0 {
		window = drainMs[0]
	}
	sub := &Subscription{
		src:     src,
		policy:  policy,
		items:   make(chan string, capacity),
		cancel:  make(chan struct{}),
		term:    make(chan struct{}),
		drainMs: window,
	}
	src.mu.Lock()
	src.subs = append(src.subs, sub)
	terminal := src.state != "open"
	state, reason := src.state, src.faultReason
	src.mu.Unlock()
	_revlStreamMu.Lock()
	_revlStreamSubs = append(_revlStreamSubs, sub)
	_revlStreamMu.Unlock()
	hostRecord("stream.subscribe")
	revlHostAcquire()
	if terminal {
		sub.terminate(state, reason)
	}
	return sub
}

// StreamSubscribeReplay is `subscribe <src> replay(<n>)` (design §4.5): the
// subscription StreamSubscribe opens, followed by the newest `n` items the
// provider holds, delivered through the PROVIDER's own forward path before any
// live item. So a replayed item takes the combinator chain, the declared buffer
// and the overflow policy exactly as a live one does, a backlog larger than the
// buffer is ordinary backpressure rather than a special case, and each one is
// traced `stream.replay <item>`: the py reference's `Stream.subscribe`,
// statement for statement.
//
// `src` is the head the emitter built, which may be a combinator chain; the
// backlog lives on the provider at its root. The frontend refuses a replay on a
// `merge(a, b)` fan-in, so the walk up the chain always ends at one source. The
// subscribe and the replay run under the provider's `emitMu`, so a live
// emission on another goroutine lands after the backlog, never inside it.
//
// Only the last-n form reaches this tier. The durable `replay(from: …)` cursor
// is refused by name at emit time: its worth is §4.9's crash recovery, which is
// the py reference tier's WAL.
func StreamSubscribeReplay(src *Stream, n int, policy string, capacity int,
	drainMs ...int64) *Subscription {
	root := src
	for up := root.stageUpstream(); up != nil; up = root.stageUpstream() {
		root = up
	}
	root.emitMu.Lock()
	defer root.emitMu.Unlock()
	sub := StreamSubscribe(src, policy, capacity, drainMs...)
	root.mu.Lock()
	held := root.backlog
	if n < len(held) {
		held = held[len(held)-n:]
	}
	backlog := append([]string(nil), held...)
	root.mu.Unlock()
	for _, item := range backlog {
		hostRecord("stream.replay " + item)
		root.forward(item)
	}
	return sub
}

// stageUpstream is the stream a combinator link reads from, or nil when this
// stream is not a link (a provider, or a merge).
func (s *Stream) stageUpstream() *Stream {
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.kind == "stage" && len(s.up) == 1 {
		return s.up[0]
	}
	return nil
}

// deliver buffers one item under the declared overflow policy (§4.4). The
// return is whether the delivery was ACCEPTED — a `false` is backpressure the
// provider sees, never a silent drop. The four arms mirror the py reference
// (backends/python/runtime.py `Subscription._deliver`) statement for statement:
//
//	error (default)  a full bounded buffer is a terminal `Faulted(overflow)`
//	drop_newest      discard the incoming item, RECORDED (never silent)
//	drop_oldest      evict the buffer head, keep the newest, RECORDED
//	block            REFUSE the delivery and pause the provider until the
//	                 consumer drains
func (sub *Subscription) deliver(item string) bool {
	sub.mu.Lock()
	if sub.closed || sub.termed {
		sub.mu.Unlock()
		return false
	}
	if sub.paused {
		// `block`: the provider is SUSPENDED and stays suspended until this
		// subscription resumes. Refusing here rather than at the capacity check
		// is what makes the pause a state and not a per-item coincidence.
		sub.mu.Unlock()
		return false
	}
	select {
	case sub.items <- item:
		sub.mu.Unlock()
		return true
	default:
	}
	switch sub.policy {
	case "drop_newest":
		// lossy-tolerant telemetry: discard the INCOMING item. Opted into at
		// `subscribe`, and recorded — loss is never silent.
		sub.mu.Unlock()
		hostRecord("stream.drop_newest " + item)
		return true
	case "drop_oldest":
		// latest-wins gauges: evict the buffer head, keep the newest item. The
		// eviction and the push happen under `sub.mu`, so two providers feeding
		// one subscription cannot interleave into a lost slot.
		evicted := ""
		select {
		case evicted = <-sub.items:
		default:
		}
		select {
		case sub.items <- item:
		default:
		}
		sub.mu.Unlock()
		hostRecord("stream.drop_oldest " + evicted)
		return true
	case "block":
		// the provider suspends until the consumer drains: the delivery is
		// REFUSED (so `Emit` returns false and the provider knows) and the
		// subscription enters the reserved `Paused` state. No implicit retry —
		// the provider re-emits once the subscription is Active again.
		sub.paused = true
		sub.mu.Unlock()
		hostRecord("stream.paused")
		// §8: with a declared window the resume is the window's, not the
		// consumer's, so arm it here — the moment the pause begins.
		sub.armDrain()
		return false
	default: // "" | "error"
		sub.mu.Unlock()
		hostRecord("stream.overflow")
		sub.terminate("faulted", "overflow")
		return false
	}
}

// maybeResume releases a `block`-paused provider once the consumer has drained
// an item. EAGER with no declared window, matching the py reference's
// `Subscription._maybe_resume` when `drain_ms` is None (§4.4). With a window
// declared, draining alone does NOT resume: only a clock `advance` past the
// window does (§8), which is the whole observable difference a window makes.
func (sub *Subscription) maybeResume() {
	sub.mu.Lock()
	if !sub.paused || sub.closed || len(sub.items) >= cap(sub.items) ||
		sub.drainMs > 0 {
		sub.mu.Unlock()
		return
	}
	sub.paused = false
	sub.mu.Unlock()
	hostRecord("stream.resume")
}

// armDrain arms the §8 drain window against the clock coeffect, at most one at
// a time. A no-op when no window is declared, so a window-free subscription
// never touches the scheduler.
//
// The window is a REVERTIBLE SCHEDULE like any timer: arming registers a firing
// and `Close` cancels it, so a subscription torn down while Paused leaves no
// armed window behind and the R1 residue proof stays exact.
func (sub *Subscription) armDrain() {
	sub.mu.Lock()
	if sub.drainMs <= 0 || sub.closed || sub.drainCancel != nil {
		sub.mu.Unlock()
		return
	}
	ms := sub.drainMs
	sub.mu.Unlock()
	// Armed OUTSIDE `sub.mu`: the scheduler takes the clock lock, and a firing
	// body takes `sub.mu`, so holding both here would be the one lock order
	// this runtime does not otherwise use.
	cancel := streamArmDrain(ms, sub.drainFire)
	sub.mu.Lock()
	if sub.closed || sub.drainCancel != nil {
		// raced a Close (or a second arm): cancel the one nobody will own.
		sub.mu.Unlock()
		cancel()
		return
	}
	sub.drainCancel = cancel
	sub.mu.Unlock()
}

// drainFire is one drain-window firing, driven by RevlClockAdvance — a step in
// the timeline, not a wall-clock wake-up. It resumes the provider if the
// consumer has made room, and re-arms for the next window if it has not, so a
// consumer that never drains keeps the provider suspended instead of being
// handed items it cannot take (mirrors backends/python/runtime.py
// `Subscription._drain_fire`).
func (sub *Subscription) drainFire() {
	sub.mu.Lock()
	sub.drainCancel = nil
	if sub.closed || !sub.paused {
		sub.mu.Unlock()
		return
	}
	if len(sub.items) >= cap(sub.items) {
		sub.mu.Unlock()
		sub.armDrain()
		return
	}
	sub.paused = false
	sub.mu.Unlock()
	hostRecord("stream.resume")
}

// cancelDrain is the armed window's inverse, run by the bracket inverse.
func (sub *Subscription) cancelDrain() {
	sub.mu.Lock()
	cancel := sub.drainCancel
	sub.drainCancel = nil
	sub.mu.Unlock()
	if cancel != nil {
		cancel()
	}
}

// State is the design's state index (§1) as this runtime sees it: `closed` once
// the cancel channel is tripped, `paused` while a `block`-policy buffer is full,
// `active` otherwise.
func (sub *Subscription) State() string {
	sub.mu.Lock()
	defer sub.mu.Unlock()
	if sub.closed {
		return "closed"
	}
	if sub.paused {
		return "paused"
	}
	return "active"
}

func (sub *Subscription) terminate(kind string, reason string) {
	sub.mu.Lock()
	if sub.closed || sub.termed {
		sub.mu.Unlock()
		return
	}
	sub.termed = true
	sub.kind, sub.reason = kind, reason
	sub.mu.Unlock()
	close(sub.term)
}

// Next parks until an item, a provider terminal, or the cancel channel.
// Returns the item; `StreamClosed` on a `Closed` terminal (an orderly provider
// close, or the owner's own `Close` tripping the cancel channel); an error on a
// `Faulted` one.
//
// CANCELLATION-FIRST (§9 Part A): the cancel channel is probed BEFORE the
// buffer, so a `Close` racing a buffered item still wins. Go's `select` picks
// among ready cases at RANDOM, which is exactly why the priority is spelled as
// non-blocking probes ahead of the blocking select instead of left to it.
func (sub *Subscription) Next() (any, error) {
	select {
	case <-sub.cancel:
		return StreamClosed, nil
	default:
	}
	select {
	case item := <-sub.items:
		// draining may release a `block`-paused provider (§4.4)
		sub.maybeResume()
		return item, nil
	default:
	}
	select {
	case <-sub.term:
		return sub.terminal()
	default:
	}
	// The blocking cancel-channel select. Whichever arrives first ends the park,
	// and the cancel case is the one TEARDOWN closes from another goroutine —
	// the reason a parked `Next` can never make the bracket inverse unreachable.
	select {
	case <-sub.cancel:
		return StreamClosed, nil
	case item := <-sub.items:
		// draining may release a `block`-paused provider (§4.4)
		sub.maybeResume()
		return item, nil
	case <-sub.term:
		return sub.terminal()
	}
}

func (sub *Subscription) terminal() (any, error) {
	sub.mu.Lock()
	kind, reason := sub.kind, sub.reason
	sub.mu.Unlock()
	if kind == "faulted" {
		if reason == "" {
			reason = "faulted"
		}
		return nil, fmt.Errorf("stream faulted: %s", reason)
	}
	return StreamClosed, nil
}

// Close is the bracket inverse: trip the cancel channel synchronously, detach
// the listener, release the slot. Infallible, idempotent, and it NEVER waits
// for a parked `Next` to drain — closing `cancel` is what resolves that park.
//
// A DERIVED upstream (a `merge(a, b)` fan-in) is owned by this subscription
// rather than by a bracket of its own, so closing here closes it too — and
// closing a merge is what detaches it from both sources. The sources stay on
// their own brackets, which keeps the LIFO close-order proof exact.
func (sub *Subscription) Close() bool {
	sub.mu.Lock()
	if sub.closed {
		sub.mu.Unlock()
		return false
	}
	sub.closed = true
	sub.mu.Unlock()
	close(sub.cancel)
	// §8: an armed drain window is a live schedule this bracket owns — cancel it
	// here, or a subscription torn down while Paused would leave one behind.
	sub.cancelDrain()
	sub.src.detach(sub)
	hostRecord("stream.close")
	revlHostRelease()
	if sub.src.kind != "source" {
		sub.src.Close()
	}
	return true
}

// StreamPending is the residue probe: unreleased providers plus live
// (un-closed) subscriptions. Zero after a clean unload proves every bracket
// inverse ran and no host listener outlived its owner.
func StreamPending() int {
	_revlStreamMu.Lock()
	streams := append([]*Stream(nil), _revlStreams...)
	subs := append([]*Subscription(nil), _revlStreamSubs...)
	_revlStreamMu.Unlock()
	n := 0
	for _, s := range streams {
		s.mu.Lock()
		if !s.released {
			n++
		}
		s.mu.Unlock()
	}
	for _, sub := range subs {
		sub.mu.Lock()
		if !sub.closed {
			n++
		}
		sub.mu.Unlock()
	}
	return n
}

// StreamProviders is the harness handle on this package's providers in opening
// order, so a scenario can drive one (Emit/Close/Fault) from ANOTHER goroutine
// — the go mirror of the py reference's `Stream.sources()`.
func StreamProviders() []*Stream {
	_revlStreamMu.Lock()
	defer _revlStreamMu.Unlock()
	return append([]*Stream(nil), _revlStreams...)
}

// StreamLiveSubscriptions counts subscriptions whose `Close` has not run.
func StreamLiveSubscriptions() int {
	_revlStreamMu.Lock()
	subs := append([]*Subscription(nil), _revlStreamSubs...)
	_revlStreamMu.Unlock()
	n := 0
	for _, sub := range subs {
		sub.mu.Lock()
		if !sub.closed {
			n++
		}
		sub.mu.Unlock()
	}
	return n
}

// StreamReset clears the provider/subscription registry (call between scenarios).
func StreamReset() {
	_revlStreamMu.Lock()
	_revlStreams = nil
	_revlStreamSubs = nil
	_revlStreamMu.Unlock()
}
'''


# The DRAIN-WINDOW half of the stream runtime (item 130 §8). Emitted only for a
# document that declares `policy block drain <t>` (`_COMP_NEEDS_STREAM_DRAIN`),
# which also pulls in the clock coeffect + timer scheduler the window rides
# (`_COMP_NEEDS_TIMER`, item 57) — so a window-free stream program keeps the
# exact preamble it emitted before, with no scheduler in it.
#
# All the window LOGIC (arm / fire / re-arm / cancel) lives in the main stream
# preamble beside the `block` policy it belongs to; this installs the one thing
# that needs the scheduler, so the two halves can be emitted independently.
_STREAM_DRAIN_PREAMBLE = '''// ---- the `block` drain window on the clock coeffect (item 130 §8) ----
// The window fires on RevlClockAdvance, so a resume is a deterministic step in
// the timeline — the same answer the py reference gives for the same source —
// rather than a wall-clock guess. Arming takes the scheduler's live-resource
// slot and cancelling returns it, so a window abandoned at teardown is residue
// the R1 proof already counts.

func init() {
	streamArmDrain = func(ms int64, body func()) func() bool {
		return revlScheduleAfter(ms, body).Cancel
	}
}
'''

# The typed-EVENT half of the stream runtime (item 130 Slice 5, design §6). A
# faithful mirror of backends/python/runtime.py's `EventContract`/`_json_schema_error`
# and backends/typescript/runtime.ts's, spelt for Go. Emitted only for a document
# with an `on … as` handler (`_COMP_NEEDS_STREAM_EVENT`), which also pulls in the
# `encoding/json` import, so a plain `every … in` program is untouched.
#
# An event is a `Stream[T]` element with a contract, so this holds exactly the
# two things events add over the stream protocol and nothing else: the SCHEMA
# every delivered item is validated against before the body runs, and the bounded
# window of recently admitted KEYS that collapses a redelivery. Everything else —
# the subscription bracket, the cancellation-first `next`, the terminal handling,
# the LIFO teardown — is the Slice 3/4 machinery, untouched.
#
# Go cannot RAISE the way py/ts do, so `admit` returns `(admit bool, err error)`:
# a schema violation is the `err` — the SAME shape a `Faulted` from `Next` takes,
# which the loop returns uncaught so the activation fails and the prefix reverts
# LIFO with the subscription bracket on it (§6, A8) — and a duplicate is the
# `false, nil` the loop `continue`s on. Every decision is traced
# (`event.<name> admit` / `event.<name> duplicate`), so a collapsed duplicate is
# observable rather than silent.
_STREAM_EVENT_PREAMBLE = '''// ---- typed events: the schema-and-dedup contract (item 130 Slice 5, §6) ----

// _revlJSON renders a JSON value for an error message (a faithful stand-in for
// py's repr on the derived-schema values, which are all JSON scalars/containers).
func _revlJSON(v any) string {
	b, err := json.Marshal(v)
	if err != nil {
		return fmt.Sprintf("%v", v)
	}
	return string(b)
}

// _revlJSONEqual compares two decoded JSON values by their canonical encoding —
// enough for the `const`/`enum` scalars the derived schema uses, and total (it
// never panics on a non-comparable value the way `==` on `any` would).
func _revlJSONEqual(a, b any) bool {
	return _revlJSON(a) == _revlJSON(b)
}

func _revlJSONTypeName(v any) string {
	switch v.(type) {
	case nil:
		return "null"
	case []any:
		return "array"
	case map[string]any:
		return "object"
	case string:
		return "string"
	case float64:
		return "number"
	case bool:
		return "boolean"
	default:
		return "unknown"
	}
}

// _revlJSONTypeOk mirrors py's `_json_type_ok`: a decoded JSON number is a
// float64, `integer` is one with no fractional part (and not NaN), `object` is a
// map that is neither null nor an array.
func _revlJSONTypeOk(value any, jsonType string) bool {
	switch jsonType {
	case "object":
		_, ok := value.(map[string]any)
		return ok
	case "array":
		_, ok := value.([]any)
		return ok
	case "string":
		_, ok := value.(string)
		return ok
	case "integer":
		f, ok := value.(float64)
		return ok && f == f && f == float64(int64(f))
	case "number":
		f, ok := value.(float64)
		return ok && f == f
	case "boolean":
		_, ok := value.(bool)
		return ok
	case "null":
		return value == nil
	default:
		return true
	}
}

// _revlJSONSchemaError validates a decoded JSON value against the derived
// JSON-Schema subset the revl mapping emits (item 257, §3) — the same subset an
// event's derived schema uses. Returns the FIRST violation, or "" when the value
// conforms. A faithful mirror of backends/python/runtime.py `_json_schema_error`:
// primitive `type`, `const`, `enum`, `nullable`, `properties`/`required`/
// `additionalProperties` (bool or schema), `items`, and a discriminated `oneOf`.
// No `$ref` (cyclic types are refused), so the walk is finite.
func _revlJSONSchemaError(value any, schema any, path string) string {
	s, ok := schema.(map[string]any)
	if !ok {
		return ""
	}
	if c, has := s["const"]; has {
		if !_revlJSONEqual(value, c) {
			return fmt.Sprintf("%s: expected const %s, got %s", path, _revlJSON(c), _revlJSON(value))
		}
		return ""
	}
	if e, has := s["enum"]; has {
		for _, arm := range _revlAsArray(e) {
			if _revlJSONEqual(value, arm) {
				return ""
			}
		}
		return fmt.Sprintf("%s: %s is not one of %s", path, _revlJSON(value), _revlJSON(e))
	}
	if o, has := s["oneOf"]; has {
		matches := 0
		for _, arm := range _revlAsArray(o) {
			if _revlJSONSchemaError(value, arm, path) == "" {
				matches++
			}
		}
		if matches == 1 {
			return ""
		}
		if matches == 0 {
			return fmt.Sprintf("%s: value matches no arm of the union (a well-formed value names exactly one constructor)", path)
		}
		return fmt.Sprintf("%s: value is ambiguous, matching %d union arms", path, matches)
	}
	if nb, _ := s["nullable"].(bool); nb && value == nil {
		return ""
	}
	jsonType, hasType := s["type"].(string)
	if hasType && !_revlJSONTypeOk(value, jsonType) {
		return fmt.Sprintf("%s: expected type %q, got %s", path, jsonType, _revlJSONTypeName(value))
	}
	if obj, isObj := value.(map[string]any); jsonType == "object" || isObj {
		if !isObj {
			return ""
		}
		props, _ := s["properties"].(map[string]any)
		for _, rn := range _revlAsArray(s["required"]) {
			name, _ := rn.(string)
			if _, present := obj[name]; !present {
				return fmt.Sprintf("%s: missing required property %q", path, name)
			}
		}
		extra, hasExtra := s["additionalProperties"]
		for k, item := range obj {
			if ps, ok := props[k]; ok {
				if e := _revlJSONSchemaError(item, ps, path+"."+k); e != "" {
					return e
				}
			} else if hasExtra {
				if b, isBool := extra.(bool); isBool {
					if !b {
						return fmt.Sprintf("%s: unexpected property %q", path, k)
					}
				} else if em, isMap := extra.(map[string]any); isMap {
					if e := _revlJSONSchemaError(item, em, path+"."+k); e != "" {
						return e
					}
				}
			}
		}
	}
	if arr, isArr := value.([]any); jsonType == "array" && isArr {
		if items, ok := s["items"].(map[string]any); ok {
			for i, item := range arr {
				if e := _revlJSONSchemaError(item, items, fmt.Sprintf("%s[%d]", path, i)); e != "" {
					return e
				}
			}
		}
	}
	return ""
}

func _revlAsArray(v any) []any {
	a, _ := v.([]any)
	return a
}

// EventContract is the contract half of a typed event (design §6). The dedup
// memory is a fixed-size LRU of key values, CONSTANT per handler, so it is not
// the per-item accumulation §4.7 refuses; being bounded also bounds what it
// claims — a redelivery further apart than the window runs the handler again
// (a collapse, not a durable exactly-once claim, which needs §4.5).
type EventContract struct {
	name   string
	schema any
	key    string
	window int
	seen   []any // admitted keys, oldest first (a bounded LRU)
}

// StreamContract builds the per-handler contract an `on <Event> as … in <sub>`
// opens. One per handler, built ONCE before the loop — never per delivered item,
// which is what keeps the dedup memory constant in the length of the stream.
// The schema arrives as its JSON text and is decoded once here.
func StreamContract(name string, schemaJSON string, key string, window int) *EventContract {
	var schema any
	_ = json.Unmarshal([]byte(schemaJSON), &schema)
	if window < 1 {
		window = 1
	}
	return &EventContract{name: name, schema: schema, key: key, window: window}
}

// admit checks one delivered item against the contract: (true, nil) to run the
// body, (false, nil) to collapse a duplicate, (false, err) to FAULT on a schema
// violation. Validation comes FIRST: the key read below is only sound because
// the schema already proved the item is an object carrying that field, so no
// malformed item reaches the dedup table (or the body).
func (c *EventContract) admit(item any, where string) (bool, error) {
	raw, ok := item.(string)
	if !ok {
		return false, fmt.Errorf("%s: event %s item is not a delivered value", where, c.name)
	}
	var v any
	if err := json.Unmarshal([]byte(raw), &v); err != nil {
		return false, fmt.Errorf("%s: event %s item is not decodable JSON: %v", where, c.name, err)
	}
	if e := _revlJSONSchemaError(v, c.schema, "$"); e != "" {
		return false, fmt.Errorf("%s: event %s item failed its schema: %s", where, c.name, e)
	}
	obj, _ := v.(map[string]any)
	k := obj[c.key]
	for i, s := range c.seen {
		if _revlJSONEqual(s, k) {
			// move-to-end: most-recently seen.
			c.seen = append(append(c.seen[:i:i], c.seen[i+1:]...), k)
			hostRecord("event." + c.name + " duplicate")
			return false, nil
		}
	}
	c.seen = append(c.seen, k)
	for len(c.seen) > c.window {
		c.seen = c.seen[1:]
	}
	hostRecord("event." + c.name + " admit")
	return true, nil
}
'''


# The pure-tier runtime preamble. Groups are emitted only when used, but every
# helper here is an ordinary package-level declaration — Go never errors on an
# unused func/type, only on unused imports (which is why the group flags gate
# the `import` block, not the helpers).
_V3_OPT_PREAMBLE = '''// ---- built-in Opt as a two-value struct (item 434 (d)) ----------------
// A present-flag + value struct, not a sealed interface: a Some carrying a
// non-pointer payload no longer heap-boxes to satisfy an interface, so an Opt
// that escapes a function or lands in a collection costs no allocation. `Ok`
// discriminates; `None` is the zero value (Ok == false), matching the (T, bool)
// return shape the component (v1/v2) tier already uses.
type RevlOpt[T any] struct {
\tValue T
\tOk    bool
}

func revlOptMap[A any, B any](o RevlOpt[A], f func(A) B) RevlOpt[B] {
\tif o.Ok {
\t\treturn RevlOpt[B]{Value: f(o.Value), Ok: true}
\t}
\treturn RevlOpt[B]{}
}

func revlOptOr[T any](o RevlOpt[T], d T) T {
\tif o.Ok {
\t\treturn o.Value
\t}
\treturn d
}
'''

# Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): total on the ASCII digits
# with an optional leading `-`, RevlNone otherwise. Parsed by hand (no
# strconv) so the helper needs no import; the uint64 accumulator allows the
# one out-of-i64-magnitude digit string that is still IN range — `-9223372036854775808`
# (Int.MIN) — while every larger magnitude is None, matching the Int bound.
#
# The bound is checked BEFORE the accumulate step, not after it. `n*10 + d` is
# uint64 arithmetic and wraps silently, so a post-step `n > lim` test can be
# passed by a magnitude that wrapped back under it: at n == 2**63 the next
# `n*10` is exactly 5*2**64 and wraps to 0, so `"92233720368547758080"` (and
# every other digit string whose running value lands back in [0, 2**63] mod
# 2**64) was accepted and answered a VALUE where every other tier answers None.
# `n > (lim-d)/10` is the same pre-check the wasm helper makes, and it is exact:
# it admits n*10+d iff that product is <= lim.
_V3_PARSE_INT_HELPER = '''// ---- Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int) ----------------
func revlParseInt(s string) RevlOpt[int64] {
\tif s == "" {
\t\treturn RevlOpt[int64]{}
\t}
\tneg := false
\ti := 0
\tif s[0] == '-' {
\t\tneg = true
\t\ti = 1
\t\tif len(s) == 1 {
\t\t\treturn RevlOpt[int64]{}
\t\t}
\t}
\tconst lim = uint64(9223372036854775808) // Int.MAX + 1
\tvar n uint64
\tfor ; i < len(s); i++ {
\t\tc := s[i]
\t\tif c < '0' || c > '9' {
\t\t\treturn RevlOpt[int64]{}
\t\t}
\t\td := uint64(c - '0')
\t\tif n > (lim-d)/10 {
\t\t\treturn RevlOpt[int64]{}
\t\t}
\t\tn = n*10 + d
\t}
\tif neg {
\t\tif n == lim {
\t\t\treturn RevlOpt[int64]{Value: -9223372036854775807 - 1, Ok: true}
\t\t}
\t\treturn RevlOpt[int64]{Value: -int64(n), Ok: true}
\t}
\tif n == lim {
\t\treturn RevlOpt[int64]{}
\t}
\treturn RevlOpt[int64]{Value: int64(n), Ok: true}
}
'''

_V3_RESULT_PREAMBLE = '''// ---- built-in Result as a two-value struct (item 434 (d)) -------------
// An Ok/Err-flag + two payload struct, not a sealed interface: an Ok or Err
// carrying a non-pointer payload no longer heap-boxes to satisfy an interface,
// so a Result that escapes a function or lands in a collection costs no
// allocation (the same argument, and the same shape, as the Opt conversion
// above). `Ok` discriminates; `OkV` holds the Ok payload and `ErrV` the Err
// payload, each the zero value on the other arm. reflect.DeepEqual stays a
// correct value equality: two Ok values compare their `OkV` (matching `ErrV`
// zero), an Ok and an Err differ on `Ok`.
type RevlResult[T any, E any] struct {
\tOkV  T
\tErrV E
\tOk   bool
}
'''

# The COMPONENT (v1/v2 cordis-go) tier keeps Result as a sealed interface:
# there, a regular Result flows as a `(T, E, bool)` tuple in call positions
# (`_go_comp_match_tuple`), and the ONLY concrete RevlResult values are the
# ones a witnessed `@go` extern hand-constructs — `return RevlOk[..]{Value: x}`
# / `RevlErr[..]{..}` — for stc-go's single-value `ctx.Effect` acquire, which
# `_emit_witnessed_step` then discriminates with a `RevlOk[..]` type assertion.
# That hand-written extern surface is the load-bearing contract item 434 (d)'s
# Opt conversion (PR #422) deliberately left the interface in place for, so the
# struct rewrite is confined to the pure v3 tier and this tier is untouched.
_COMP_RESULT_PREAMBLE = '''// ---- built-in Result as a generic sealed interface --------------------
type RevlResult[T any, E any] interface{ isRevlResult() }
type RevlOk[T any, E any] struct{ Value T }

func (RevlOk[T, E]) isRevlResult() {}

type RevlErr[T any, E any] struct{ Value E }

func (RevlErr[T, E]) isRevlResult() {}
'''

_V3_MAP_PREAMBLE = '''// ---- Map value type (docs/stdlib-2.0.md §Map): persistent Go maps -----
func revlMapSet[K comparable, V any](m map[K]V, k K, v V) map[K]V {
	out := make(map[K]V, len(m)+1)
	for kk, vv := range m {
		out[kk] = vv
	}
	out[k] = v
	return out
}

func revlMapGet[K comparable, V any](m map[K]V, k K) RevlOpt[V] {
	if v, ok := m[k]; ok {
		return RevlOpt[V]{Value: v, Ok: true}
	}
	return RevlOpt[V]{}
}

func revlMapHas[K comparable, V any](m map[K]V, k K) bool {
	_, ok := m[k]
	return ok
}

func revlMapRemove[K comparable, V any](m map[K]V, k K) map[K]V {
	out := make(map[K]V, len(m))
	for kk, vv := range m {
		if kk != k {
			out[kk] = vv
		}
	}
	return out
}

// revlMapKeys yields the keys in ascending canonical Str order (UTF-8 byte
// lexicographic, which go `string <` is exactly, and slices.Sort orders
// []string by `<`, so the emitted order is identical to the hand-rolled
// insertion sort this replaced). Map.keys() IS the iteration surface for Map
// (docs/stdlib-2.0.md §Map), so it sits on the path of every map traversal a
// program does: O(n log n), not the O(n^2) the "keys come in small sets"
// premise assumed (roadmap item 434 (h)).
func revlMapKeys[V any](m map[string]V) []string {
	keys := make([]string, 0, len(m))
	for k := range m {
		keys = append(keys, k)
	}
	slices.Sort(keys)
	return keys
}
'''

# A `Map` subscript reads by key and a MISS faults, on every tier (issue #957):
# `m[k]` is the partial form and `m.lookup(k)` the total one, the same split
# docs/stdlib-2.0.md §index pins for the List. A bare Go `m[k]` answers the zero
# value instead, which is the silent wrong answer this issue exists to remove.
# The reason is spelled identically on all five tiers, as `revl: Int overflow`
# already is. Gated separately from _V3_MAP_PREAMBLE so a document that only
# uses the Map METHODS is byte-identical.
_MAP_MISS_MSG = "revl: map index: no entry for key"
_V3_MAP_INDEX_HELPER = '''// revlMapIndex is the Map subscript `m[k]`: a miss FAULTS (#957), where
// `m.lookup(k)` is the total form that answers Opt.
func revlMapIndex[K comparable, V any](m map[K]V, k K) V {
\tv, ok := m[k]
\tif !ok {
\t\tpanic("%s")
\t}
\treturn v
}
''' % _MAP_MISS_MSG

_V3_ANY_INDEX_HELPER = '''// revlAnyIndex is the subscript `v[k]` where `v` is statically `Any` (issue
// #1356). Go's index operator is type-directed and an interface value has
// none, so the read goes through reflection, exactly as python and typescript
// read a value whose shape only the runtime knows. A miss, an out-of-range
// position and a value that is not indexable all FAULT, which is the answer
// the same subscript gives on every other tier.
func revlAnyIndex(v any, k any) any {
\trv := reflect.ValueOf(v)
\tswitch rv.Kind() {
\tcase reflect.Map:
\t\tkv := reflect.ValueOf(k)
\t\tif kv.IsValid() && kv.Type().ConvertibleTo(rv.Type().Key()) {
\t\t\tif e := rv.MapIndex(kv.Convert(rv.Type().Key())); e.IsValid() {
\t\t\t\treturn e.Interface()
\t\t\t}
\t\t}
\t\tpanic("revl: map index: no entry for key")
\tcase reflect.Slice, reflect.Array:
\t\ti, ok := k.(int64)
\t\tif !ok {
\t\t\tpanic("revl: list index: position is not an Int")
\t\t}
\t\tif i < 0 || i >= int64(rv.Len()) {
\t\t\tpanic("revl: list index: out of range")
\t\t}
\t\treturn rv.Index(int(i)).Interface()
\t}
\tpanic("revl: index: value is not indexable")
}
'''

_V3_FTOA_HELPER = r'''// revlFtoa renders a Float as ECMAScript Number::toString does (the canonical
// cross-tier Float -> Str form, docs/strings.md): shortest round-trip digits,
// "1e+21"/"NaN"/"Infinity", a whole-number float as "0", negative zero as "0".
func revlFtoa(x float64) string {
	if math.IsNaN(x) {
		return "NaN"
	}
	if math.IsInf(x, 1) {
		return "Infinity"
	}
	if math.IsInf(x, -1) {
		return "-Infinity"
	}
	if x == 0 {
		return "0"
	}
	sign := ""
	if x < 0 {
		sign = "-"
		x = -x
	}
	s := strconv.FormatFloat(x, 'e', -1, 64) // shortest mantissa: d[.ddd]e±dd
	mant := s
	exp := 0
	if e := strings.IndexByte(s, 'e'); e >= 0 {
		mant = s[:e]
		exp, _ = strconv.Atoi(s[e+1:])
	}
	intpart := mant
	frac := ""
	if d := strings.IndexByte(mant, '.'); d >= 0 {
		intpart = mant[:d]
		frac = mant[d+1:]
	}
	digits := intpart + frac
	point := len(intpart) + exp
	i := 0
	for i < len(digits)-1 && digits[i] == '0' {
		i++
		point--
	}
	digits = digits[i:]
	j := len(digits)
	for j > 1 && digits[j-1] == '0' {
		j--
	}
	digits = digits[:j]
	if digits == "0" {
		return "0"
	}
	k := len(digits)
	n := point
	var body string
	switch {
	case k <= n && n <= 21:
		body = digits + strings.Repeat("0", n-k)
	case 0 < n && n <= 21:
		body = digits[:n] + "." + digits[n:]
	case -6 < n && n <= 0:
		body = "0." + strings.Repeat("0", -n) + digits
	default:
		e := n - 1
		m := digits
		if k > 1 {
			m = digits[:1] + "." + digits[1:]
		}
		esign := "+"
		if e < 0 {
			esign = "-"
			e = -e
		}
		body = m + "e" + esign + strconv.Itoa(e)
	}
	return sign + body
}'''

# `List.indexOf` over an element `==` cannot compare. Go `==` is a COMPILE
# ERROR on a slice, or on a struct holding one, so `revlListIndexOf[T
# comparable]` could not be instantiated for a `List[List[T]]` at all. This is
# the element-wise sibling of the `==` arm's own scalar/`revlEq` split, and it
# lives beside `revlEq` rather than in the unconditional stdlib preamble
# because it CALLS it: emitting it where `revlEq` may be absent would leave an
# undefined reference in every module that touches the stdlib.
_V3_LIST_INDEX_OF_EQ = """func revlListIndexOfEq[T any](xs []T, x T) int64 {
\tfor i, v := range xs {
\t\tif revlEq(v, x) {
\t\t\treturn int64(i)
\t\t}
\t}
\treturn -1
}"""


_V3_STDLIB_PREAMBLE = '''// ---- stdlib builtins (docs/stdlib-2.0.md); positions are code-point based
func revlStrLen(s string) int64 { return int64(utf8.RuneCountInString(s)) }

// revlStrSlice walks to the byte offsets of code points a and b and returns
// the substring between them. A Go substring shares the receiver's bytes, so
// the slice itself allocates nothing (item 434 (g): the `[]rune(s)` form
// measured 2 allocs / 328 B against 0 / 0 for the hand-written byte walk).
// Code-point indexing and clamping are unchanged: `[]rune(s)` and this walk
// both count one index per invalid byte, so the offsets agree. Only the
// CONTENT of an invalid byte differs — `[]rune` substitutes U+FFFD — so an
// invalid byte inside the requested range falls back to the old materializing
// form and answers exactly what it always did.
func revlStrSlice(s string, a, b int64) string {
\tn := int64(utf8.RuneCountInString(s))
\t// JS/Python slice semantics (docs/stdlib-2.0.md §slice): a negative bound
\t// counts from the end, then both bounds clamp into range; never panics.
\tif a < 0 {
\t\ta += n
\t}
\tif a < 0 {
\t\ta = 0
\t}
\tif a > n {
\t\ta = n
\t}
\tif b < 0 {
\t\tb += n
\t}
\tif b < 0 {
\t\tb = 0
\t}
\tif b > n {
\t\tb = n
\t}
\tif b < a {
\t\tb = a
\t}
\tlo, hi, i := len(s), len(s), int64(0)
\tfor off := 0; off < len(s); {
\t\tif i == a {
\t\t\tlo = off
\t\t}
\t\tif i == b {
\t\t\thi = off
\t\t\tbreak
\t\t}
\t\tr, w := utf8.DecodeRuneInString(s[off:])
\t\tif r == utf8.RuneError && w == 1 && i >= a {
\t\t\treturn string([]rune(s)[a:b])
\t\t}
\t\toff += w
\t\ti++
\t}
\treturn s[lo:hi]
}

// revlStrIndexOf answers the code-point index of sub in s. Valid UTF-8 is
// self-synchronizing — the first byte of a valid needle is never a
// continuation byte — so a byte match found by strings.Index always starts on
// a code-point boundary and answers the same question as the code-point scan,
// with no copy and with the standard library's search instead of the naive
// O(n*m) one (item 434 (g): 1 alloc / 320 B before, 0 / 0 hand-written).
// Invalid UTF-8 on either side keeps the old `[]rune` scan, where each invalid
// byte compares as U+FFFD.
func revlStrIndexOf(s, sub string) int64 {
\tif sub == "" {
\t\treturn 0
\t}
\tif utf8.ValidString(s) && utf8.ValidString(sub) {
\t\tb := strings.Index(s, sub)
\t\tif b < 0 {
\t\t\treturn -1
\t\t}
\t\treturn int64(utf8.RuneCountInString(s[:b]))
\t}
\trs := []rune(s)
\trn := []rune(sub)
\tif len(rn) > len(rs) {
\t\treturn -1
\t}
\tfor i := 0; i+len(rn) <= len(rs); i++ {
\t\tok := true
\t\tfor j := range rn {
\t\t\tif rs[i+j] != rn[j] {
\t\t\t\tok = false
\t\t\t\tbreak
\t\t\t}
\t\t}
\t\tif ok {
\t\t\treturn int64(i)
\t\t}
\t}
\treturn -1
}

func revlStrConcat(a, b string) string { return a + b }

// revlStrSplit's empty-separator branch walks bytes and hands out substrings,
// which share s's bytes, instead of materializing `[]rune(s)` and allocating a
// fresh one-code-point string per element (item 434 (g)). An invalid byte
// still yields U+FFFD, exactly as `[]rune(s)` did.
func revlStrSplit(s, sep string) []string {
\tif sep == "" {
\t\tout := make([]string, 0, utf8.RuneCountInString(s))
\t\tfor off := 0; off < len(s); {
\t\t\tr, w := utf8.DecodeRuneInString(s[off:])
\t\t\tif r == utf8.RuneError && w == 1 {
\t\t\t\tout = append(out, string(utf8.RuneError))
\t\t\t} else {
\t\t\t\tout = append(out, s[off:off+w])
\t\t\t}
\t\t\toff += w
\t\t}
\t\treturn out
\t}
\treturn strings.Split(s, sep)
}

func revlStrRepeat(s string, n int64) string {
\tif n < 0 {
\t\tn = 0
\t}
\treturn strings.Repeat(s, int(n))
}

// revlStrCharAt / revlStrCharCodeAt walk to the code point at index i with
// utf8.DecodeRuneInString instead of materializing `[]rune(s)`. Both are
// code-point indexed exactly as before (docs/strings.md); the difference is
// that one read no longer allocates a copy of the whole string, so a scan loop
// stops being quadratic in bytes (item 434 (c): a 780-code-point scan measured
// 781 allocs / 2,496,127 B, one whole-string rune copy per character, against
// 0 / 0 for the hand-written `for _, r := range s`). An out-of-range index
// falls through to the `[]rune(s)[i]` it always was, so it panics with the
// same Go index-out-of-range error on exactly the same inputs.
func revlStrCharAt(s string, i int64) string {
\tif i >= 0 {
\t\tt := s
\t\tfor j := int64(0); len(t) > 0; j++ {
\t\t\tr, w := utf8.DecodeRuneInString(t)
\t\t\tif j == i {
\t\t\t\tif r == utf8.RuneError && w == 1 {
\t\t\t\t\t// invalid encoding: []rune(s) substitutes U+FFFD, so
\t\t\t\t\t// answer the replacement character, not the raw byte
\t\t\t\t\treturn string(utf8.RuneError)
\t\t\t\t}
\t\t\t\treturn t[:w] // a substring shares s's bytes: no allocation
\t\t\t}
\t\t\tt = t[w:]
\t\t}
\t}
\treturn string([]rune(s)[i])
}

func revlStrCharCodeAt(s string, i int64) int64 {
\tif i >= 0 {
\t\tt := s
\t\tfor j := int64(0); len(t) > 0; j++ {
\t\t\tr, w := utf8.DecodeRuneInString(t)
\t\t\tif j == i {
\t\t\t\treturn int64(r)
\t\t\t}
\t\t\tt = t[w:]
\t\t}
\t}
\treturn int64([]rune(s)[i])
}

func revlJoin(xs []string, sep string) string { return strings.Join(xs, sep) }

func revlListLen[T any](xs []T) int64 { return int64(len(xs)) }

func revlListSlice[T any](xs []T, a, b int64) []T {
\tn := int64(len(xs))
\t// JS/Python slice semantics (docs/stdlib-2.0.md §slice): a negative bound
\t// counts from the end, then both bounds clamp into range; never panics.
\tif a < 0 {
\t\ta += n
\t}
\tif a < 0 {
\t\ta = 0
\t}
\tif a > n {
\t\ta = n
\t}
\tif b < 0 {
\t\tb += n
\t}
\tif b < 0 {
\t\tb = 0
\t}
\tif b > n {
\t\tb = n
\t}
\tif b < a {
\t\tb = a
\t}
\tout := make([]T, b-a)
\tcopy(out, xs[a:b])
\treturn out
}

func revlListConcat[T any](a, b []T) []T {
\tout := make([]T, 0, len(a)+len(b))
\tout = append(out, a...)
\tout = append(out, b...)
\treturn out
}

func revlListPush[T any](xs []T, x T) []T {
\tout := make([]T, 0, len(xs)+1)
\tout = append(out, xs...)
\tout = append(out, x)
\treturn out
}

func revlListIndexOf[T comparable](xs []T, x T) int64 {
\tfor i, v := range xs {
\t\tif v == x {
\t\t\treturn int64(i)
\t\t}
\t}
\treturn -1
}
'''


def _emit_v3_go(ir: dict, package: str) -> str:
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    if not types and not functions and not externs and not tests:
        raise EmitError(
            "v3 IR document has no types, functions, externs, or tests to emit"
        )

    ctx = _V3GoCtx(types, functions, externs, tests)
    # Render bodies first so feature flags (fmt / stdlib) settle before imports.
    body: list[str] = []
    if types:
        body.extend(_emit_v3_go_types(types))
    if externs:
        body.extend(_emit_v3_go_externs(externs, ctx))
    global _GO_CODEC_ACTIVE
    _GO_CODEC_ACTIVE = True
    try:
        if functions:
            body.extend(_emit_v3_go_functions(functions, ctx))
        if tests:
            body.extend(_emit_v3_go_tests(tests, ctx))
    finally:
        _GO_CODEC_ACTIVE = False
    # issue #3611: the functions `decode`/`encode` call; nothing when unused
    codec = _go_codec_section(ir, types)
    body.extend(codec)

    blob = json.dumps({
        "types": types, "functions": functions,
        "externs": externs, "tests": tests,
    })
    used_opt = ("Opt[" in blob) or ('"optfield"' in blob) or ('"optcall"' in blob)
    # Str.to_int answers a RevlOpt too: the helper's return type needs the
    # Opt preamble in the module even though no `Opt[` ever appears in the
    # source (the builtin's result type is carried by the checker, not the IR).
    if ctx.needs_parse_int:
        used_opt = True
    # The Map value type (docs/stdlib-2.0.md §Map): its helpers answer Opt
    # (`lookup`), so using any of them pulls the Opt preamble in too.
    used_map = ('"maplit"' in blob) or any(
        f'"method": "{m}"' in blob for m in ("set", "lookup", "has",
                                             "size", "keys", "remove"))
    if used_map:
        used_opt = True
    # The total forms produce a Result value without the source ever
    # spelling `Result[` — their method names put Result in the module too.
    used_result = ("Result[" in blob) or any(
        f'"method": "{m}"' in blob for m in _GO_CHECKED_FORMS)
    # A `Some(literal)` / `None` / `Ok`/`Err` with no `Opt[`/`Result[` spelled
    # in the IR (element type recovered from the argument, item 280) still
    # emits the sealed types — scan the rendered body so the matching preamble
    # is never dropped and the module compiles.
    body_blob = "\n".join(body)
    if any(t in body_blob for t in ("RevlOpt[", "RevlSome[", "RevlNone[")):
        used_opt = True
    if any(t in body_blob for t in ("RevlResult[", "RevlOk[", "RevlErr[")):
        used_result = True
    # The Map SUBSCRIPT helper (issue #957) is gated on its own, not on
    # `used_map`: a document that only calls the Map methods must stay
    # byte-identical.
    used_map_index = "revlMapIndex(" in body_blob

    imports: list[str] = []
    if tests:
        imports.append('\t"testing"')
    if ctx.needs_fmt:
        imports.append('\t"fmt"')
    if ctx.needs_reflect:
        imports.append('\t"reflect"')
    strings_import = (
        '\t"strings"' if ctx.strings_alias == "strings"
        else f'\t{ctx.strings_alias} "strings"'
    )
    if ctx.used_stdlib:
        imports.append(strings_import)
        imports.append('\t"unicode/utf8"')
    if ctx.needs_ftoa:
        imports.append('\t"math"')
        imports.append('\t"strconv"')
        imports.append(strings_import)
    if ctx.needs_float_rem:
        imports.append('\t"math"')
    if ctx.needs_strconv:
        imports.append('\t"strconv"')
    if ctx.needs_strings:
        imports.append(strings_import)
    # _V3_MAP_PREAMBLE's revlMapKeys sorts with slices.Sort (item 434 (h)).
    if used_map:
        imports.append('\t"slices"')
    imports.extend(_go_codec_imports(codec))
    # packages a @go extern body hoisted via `//revl:import` (e.g. encoding/json)
    _go_refuse_extern_alias_clash(imports, ctx)
    for import_spec in sorted(ctx.extern_imports):
        imports.append(f"\t{import_spec}")

    out: list[str] = []
    out.append("// Code generated by backends/go/emit.py — DO NOT EDIT.")
    out.append("// revl -> cordis-go (ir_version 3, pure typed-core tier): ordinary Go.")
    out.append(f"package {package}")
    out.append("")
    if imports:
        out.append("import (")
        out.extend(sorted(set(imports)))
        out.append(")")
        out.append("")
    if ctx.needs_reflect:
        # Structural equality. Go `==` is a compile error on slices, so a
        # record holding a List cannot use it at all; DeepEqual compares
        # float64 with `==`, so NaN stays unequal to itself as IEEE requires.
        out.append("func revlEq(a, b any) bool { return reflect.DeepEqual(a, b) }")
        out.append("")
        out.append(_V3_LIST_INDEX_OF_EQ)
        out.append("")
    if ctx.needs_any_index:
        out.append(_V3_ANY_INDEX_HELPER)
    if ctx.needs_float_div:
        # A function, not an expression: Go rejects a *constant* `1.0 / 0.0`
        # at compile time, where IEEE defines +Inf. Through a call it is an
        # ordinary runtime float division, which is what revl specifies.
        out.append("func revlDiv(a, b float64) float64 { return a / b }")
        out.append("")
    if ctx.needs_float_lit:
        # The same move, one step earlier: a Float LITERAL is handed back
        # through a call so it is not a Go constant, and the arithmetic around
        # it is ordinary runtime float64 (issue #721).
        out.append("func revlF(v float64) float64 { return v }")
        out.append("")
    if ctx.needs_ftoa:
        out.append(_V3_FTOA_HELPER.replace(
            "strings.", f"{ctx.strings_alias}.",
        ))
        out.append("")
    if ctx.needs_overflow:
        out.append(_V3_OVERFLOW_HELPER)
        out.append("")
    if ctx.needs_overflow32:
        # Int32 traps at the i32 edge (docs/arithmetic.md). Go's int32 wraps,
        # so each op is computed in int64 (which cannot overflow for two i32
        # inputs) and range-checked before narrowing. revlToI32 is the checked
        # Int -> Int32 narrowing.
        out.append("func revlAddI32(a, b int32) int32 { return revlToI32("
                   "int64(a) + int64(b)) }")
        out.append("func revlSubI32(a, b int32) int32 { return revlToI32("
                   "int64(a) - int64(b)) }")
        out.append("func revlMulI32(a, b int32) int32 { return revlToI32("
                   "int64(a) * int64(b)) }")
        out.append("func revlToI32(v int64) int32 {")
        out.append("\tif v < -2147483648 || v > 2147483647 {")
        out.append('\t\tpanic("revl: Int32 overflow")')
        out.append("\t}")
        out.append("\treturn int32(v)")
        out.append("}")
        out.append("")
    if ctx.needs_int_arith:
        out.append("func revlDivTrunc(a, b int64) int64 {")
        out.append("\tif a == (-9223372036854775807 - 1) && b == -1 {")
        out.append('\t\tpanic("revl: Int overflow")')
        out.append("\t}")
        out.append("\treturn a / b")
        out.append("}")
        out.append("")
        out.append("func revlDivFloor(a, b int64) int64 {")
        out.append("\tif a == (-9223372036854775807 - 1) && b == -1 {")
        out.append('\t\tpanic("revl: Int overflow")')
        out.append("\t}")
        out.append("\tq := a / b")
        out.append("\tif a%b != 0 && ((a < 0) != (b < 0)) {")
        out.append("\t\tq--")
        out.append("\t}")
        out.append("\treturn q")
        out.append("}")
        out.append("")
        # Euclidean division without negating either operand. The old body
        # was `b > 0 ? divFloor(a, b) : -divFloor(a, -b)`, and BOTH negations
        # are partial in two's complement: `-b` wraps for b == Int.MIN (so
        # `a.div_euclid(Int.MIN)` answered the negation of the right quotient)
        # and the leading `-` wraps for b == -1 (so `Int.MIN.div_euclid(-1)`
        # answered Int.MIN where the true quotient 2^63 must trap). This is
        # the shape rust's std uses: truncate, then step the quotient toward
        # the divisor's sign when the truncated remainder is negative.
        out.append("func revlDivEuclid(a, b int64) int64 {")
        out.append("\tq := revlDivTrunc(a, b)")
        out.append("\tif a%b < 0 {")
        out.append("\t\tif b > 0 {")
        out.append("\t\t\tq--")
        out.append("\t\t} else {")
        out.append("\t\t\tq++")
        out.append("\t\t}")
        out.append("\t}")
        out.append("\treturn q")
        out.append("}")
        out.append("")
        out.append("func revlMod(a, b int64) int64 {")
        out.append("\tm := b")
        out.append("\tif m < 0 {")
        out.append("\t\tm = -m")
        out.append("\t}")
        out.append("\tr := a % m")
        out.append("\tif r < 0 {")
        out.append("\t\tr += m")
        out.append("\t}")
        out.append("\treturn r")
        out.append("}")
        out.append("")
    if used_opt:
        out.append(_V3_OPT_PREAMBLE)
    if ctx.needs_parse_int:
        # after the Opt preamble: revlParseInt's return type is RevlOpt
        out.append(_V3_PARSE_INT_HELPER)
    if used_result:
        out.append(_V3_RESULT_PREAMBLE)
    if used_map:
        out.append(_V3_MAP_PREAMBLE)
    if used_map_index:
        out.append(_V3_MAP_INDEX_HELPER)
    if ctx.used_stdlib:
        out.append(_V3_STDLIB_PREAMBLE.replace(
            "strings.", f"{ctx.strings_alias}.",
        ))
    out.extend(body)
    return "\n".join(out).rstrip() + "\n"


def _refuse_holes(ir: dict) -> None:
    """A typed hole is an unmet obligation, not code (docs/holes.md).

    Emitting one would put a placeholder into Go and make the Go toolchain
    the thing that complains — in its own vocabulary, about a line revl
    wrote. revl already knows the draft is unfinished, so the refusal belongs
    here, before a single character is emitted (mirrors the other five
    backends).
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
        f"refusing to emit Go: this document still has {len(found)} typed "
        f"hole(s) — {where}. A hole type-checks so the surrounding draft can "
        f"be checked, but it has no implementation and there is nothing to "
        f"lower. Fill every hole, then emit (docs/holes.md)."
    )


# A `fault test` is executed by driving a real activation and inspecting the
# runtime's residue afterwards (docs/fault-tests.md).  The cordis-go tier
# has no such driver, so it is refused loudly instead of being dropped on the
# floor: a silently-missing fault test is a guarantee nobody is checking.
def _refuse_fault_tests(ir) -> None:
    fault_tests = (ir or {}).get("fault_tests") or []
    if not fault_tests:
        return
    names = ", ".join(repr(unit.get("name")) for unit in fault_tests)
    raise EmitError(
        f"fault tests do not lower to the cordis-go tier ({names}) — `fault test` runs "
        f"on the python reference tier only (docs/fault-tests.md). Compile "
        f"this document with --backend py, or move the fault tests to a "
        f"module that is not emitted for this tier."
    )


def _refuse_deferred_emissions(ir: dict) -> None:
    """Roadmap 245 Decision 2 tier gate: a CALL to a `deferred` emission needs a
    session-owner runtime (the deferral queue and the commit verb) this tier does
    not have yet, so refuse it at emit time — surfaced through EmitError, this
    tier's existing refusal channel. The reachability check and the single
    canonical wording live in `revl.session_commit`, shared by all five ownerless
    tiers so six backends do not invent six messages; a declared-but-never-called
    deferred extern emits cleanly (call-site keyed)."""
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
        refuse_deferred_on_ownerless_tier(ir, "go")
        refuse_approval_on_ownerless_tier(ir, "go")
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
        refuse_validated_on_unvalidating_tier(ir, "go")
    except RevlError as exc:
        raise EmitError(exc.message) from None


def _refuse_codec(ir: dict) -> None:
    """Issue #3611: `decode`/`encode` run in this tier's typed core (fns and
    tests, on `_emit_v3_go` and `_emit_v3_combined`). A component body renders
    on the live stc-go side, which has no codec functions, so a form there
    refuses by name rather than emit a call to nothing (the gate reports it as
    TIER_REFUSED)."""
    from revl.codec_plan import codec_nodes
    found = codec_nodes(ir.get("components") if isinstance(ir, dict) else None)
    if found:
        raise EmitError(
            f"`{found[0]['kind']}` is not available on go yet in a component "
            f"body: it runs in this tier's fns and tests, and in a component "
            f"on the py and ts tiers (docs/stdlib-json.md)")


#: The refusals that read the WHOLE document and answer about the TIER rather
#: than about one rendering path. A hole has no implementation to lower, a
#: fault test has no driver here, and a deferred emission has no session owner
#: here, and none of that changes with which renderer the document reaches.
#:
#: Held as one list because this backend has TWO entry points -- `emit` and
#: `emit_placement` -- and a document is admissible or not regardless of which
#: one it arrives through. Issue #1379 measured what happens when each entry
#: keeps its own copy of the list: a fault test and a called `deferred`
#: emission were both refused through `emit` and ADMITTED through
#: `emit_placement`, the second emitting Go byte-identical to the same
#: document without them, so the construct was silently dropped rather than
#: lowered or refused. `tests/test_go_placement_refusals.py` asserts this
#: tuple holds every document-level refusal in the module, so the next one
#: added cannot reach only one of the two entries.
#:
#: `_refuse_stream_document_top_level` is deliberately NOT here. It is a fact
#: about a rendering path rather than about the tier: it refuses because the
#: live stc-go path drops top-level `fn`s and the pure path drops the stream's
#: component, and the combined renderer the placement path uses drops neither
#: (measured: that document places, with `func double(...)` and the stream's
#: acquisition both in the output). Adding it here would refuse documents this
#: tier can and does emit.
_DOCUMENT_REFUSALS = (
    _refuse_holes,
    _refuse_deferred_emissions,
    _refuse_validated_emissions,
    _refuse_fault_tests,
    _refuse_codec,
)


def _refuse_inadmissible_document(ir: dict) -> None:
    """Run every tier-wide refusal, in the order `emit` has always run them.

    Called from both entry points rather than mirrored into each, so there is
    one list to add to and no second one to forget."""
    for refuse in _DOCUMENT_REFUSALS:
        refuse(ir)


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
# issue #3611: `decode T from v` and `encode v` on the go tier
# --------------------------------------------------------------------------
#
# The go value of a record is a struct and of a variant a sealed interface, so
# the codec is not a run-time walk over a type table as on py and ts: the
# emitter writes one `revlDec_<T>` and one `revlEnc_<T>` per type the
# document's forms reach (`revl.codec_plan`). They read and write the value
# `json_parse` makes on this tier (`encoding/json` into `any`: `nil`, `bool`,
# `float64`, `string`, `[]any`, `map[string]any`) and give the same first
# error, word for word, as the py tier's `decode_value`.
#
# Int: `encoding/json` reads every JSON number as a float64, so an integer
# of 2^53 or more has already been rounded when `decode` sees it (2^53 + 1
# reads as 2^53). `decode` refuses such a number (`integer out of range`)
# rather than hand back a value the document did not hold: this tier decodes
# an Int in -(2^53 - 1) ..= 2^53 - 1, where py, ts and rust take the whole
# i64 range. A number
# with a fractional part is `number`, and one with none is `integer`, as the
# `validated` check on this tier counts them (`_revlJSONTypeOk`).
#
# `encode` writes a record or a variant as a `*revlJSONObject`, which keeps
# the declared member order through `json_stringify`; a `Map` is a
# `map[string]any`, which `encoding/json` writes in sorted key order (a go map
# has no insertion order to keep).

# Set while `_emit_v3_go` renders: the codec functions exist only there.
_GO_CODEC_ACTIVE = False

_GO_CODEC_RUNTIME = '''// ---- issue #3611: decode and encode ------------------------------------
type revlCodecErr struct{ Path, Expected, Found string }

type revlCodecMissingT struct{}

// revlCodecMissing stands for a record member the object does not have.
var revlCodecMissing any = &revlCodecMissingT{}

// revlJSONObject is an object `encode` writes: its keys keep their order
// through json_stringify, where a map[string]any would be sorted.
type revlJSONObject struct {
\tkeys []string
\tvals map[string]any
}

func (o *revlJSONObject) MarshalJSON() ([]byte, error) {
\tvar buf bytes.Buffer
\tbuf.WriteByte('{')
\tfor i, k := range o.keys {
\t\tif i > 0 {
\t\t\tbuf.WriteByte(',')
\t\t}
\t\tfor j, part := range []any{k, o.vals[k]} {
\t\t\tvar one bytes.Buffer
\t\t\tenc := json.NewEncoder(&one)
\t\t\tenc.SetEscapeHTML(false)
\t\t\tif err := enc.Encode(part); err != nil {
\t\t\t\treturn nil, err
\t\t\t}
\t\t\tbuf.Write(bytes.TrimRight(one.Bytes(), "\\n"))
\t\t\tif j == 0 {
\t\t\t\tbuf.WriteByte(':')
\t\t\t}
\t\t}
\t}
\tbuf.WriteByte('}')
\treturn buf.Bytes(), nil
}

func revlCodecObject(v any) (map[string]any, bool) {
\tswitch o := v.(type) {
\tcase map[string]any:
\t\treturn o, true
\tcase *revlJSONObject:
\t\treturn o.vals, true
\t}
\treturn nil, false
}

// revlCodecKeys is an object's keys in code-point order (byte order of the
// UTF-8 is the same order), so the first error is the same on every tier.
func revlCodecKeys(m map[string]any) []string {
\tkeys := make([]string, 0, len(m))
\tfor k := range m {
\t\tkeys = append(keys, k)
\t}
\tsort.Strings(keys)
\treturn keys
}

// revlJSONKind names the kind of JSON value found, never the value.
func revlJSONKind(v any) string {
\tif v == revlCodecMissing {
\t\treturn "missing"
\t}
\tswitch x := v.(type) {
\tcase nil:
\t\treturn "null"
\tcase bool:
\t\treturn "boolean"
\tcase int64:
\t\treturn "integer"
\tcase float64:
\t\tif x == math.Trunc(x) && !math.IsInf(x, 0) {
\t\t\treturn "integer"
\t\t}
\t\treturn "number"
\tcase string:
\t\treturn "string"
\tcase []any:
\t\treturn "array"
\tcase map[string]any, *revlJSONObject:
\t\treturn "object"
\t}
\treturn "non-JSON value"
}

func revlCodecFail(path, expected string, v any) *revlCodecErr {
\treturn &revlCodecErr{path, expected, revlJSONKind(v)}
}

// revlCodecInt reads an Int: an integer this tier's parse holds exactly
// (|n| < 2^53, see the note in the emitter), or the reason it is not one.
// 2^53 itself is refused: 2^53 + 1 parses to it.
func revlCodecInt(v any) (int64, string) {
\tswitch x := v.(type) {
\tcase int64:
\t\treturn x, ""
\tcase float64:
\t\tif x != math.Trunc(x) || math.IsInf(x, 0) {
\t\t\treturn 0, "number"
\t\t}
\t\tif math.Abs(x) >= 9007199254740992 {
\t\t\treturn 0, "integer out of range"
\t\t}
\t\treturn int64(x), ""
\t}
\treturn 0, revlJSONKind(v)
}
'''


def _go_codec_decoder(t: str, types: dict, err_type: str) -> list[str]:
    from revl.codec_plan import mangle, split_type, variant_expected
    gt = _go_v3_type(t, types)
    name = f"revlDec_{mangle(t)}"
    head, args = split_type(t)
    q = _go_string
    out = [f"func {name}(v any, path string) ({gt}, *revlCodecErr) {{",
           f"\tvar zero {gt}"]
    if t == "Str":
        out += ["\tif s, ok := v.(string); ok {", "\t\treturn s, nil", "\t}",
                f"\treturn zero, revlCodecFail(path, {q(t)}, v)"]
    elif t == "Int":
        out += ["\tn, why := revlCodecInt(v)", '\tif why == "" {',
                "\t\treturn n, nil", "\t}",
                f"\treturn zero, &revlCodecErr{{path, {q(t)}, why}}"]
    elif t == "Float":
        out += ["\tswitch x := v.(type) {", "\tcase float64:", "\t\treturn x, nil",
                "\tcase int64:", "\t\treturn float64(x), nil", "\t}",
                f"\treturn zero, revlCodecFail(path, {q(t)}, v)"]
    elif t == "Bool":
        out += ["\tif b, ok := v.(bool); ok {", "\t\treturn b, nil", "\t}",
                f"\treturn zero, revlCodecFail(path, {q(t)}, v)"]
    elif t == "Bytes":
        out += ["\tif s, ok := v.(string); ok {",
                "\t\tb, err := base64.StdEncoding.Strict().DecodeString(s)",
                "\t\tif err != nil {",
                f"\t\t\treturn zero, &revlCodecErr{{path, {q('Bytes (base64)')}, \"string\"}}",
                "\t\t}", "\t\treturn b, nil", "\t}",
                f"\treturn zero, revlCodecFail(path, {q('Bytes (base64)')}, v)"]
    elif head == "Opt" and len(args) == 1:
        inner = f"revlDec_{mangle(args[0])}"
        expected = f"{t} (null for None)"
        out += ["\tif v == nil {", "\t\treturn zero, nil", "\t}",
                "\tif v == revlCodecMissing {",
                f"\t\treturn zero, &revlCodecErr{{path, {q(expected)}, \"missing\"}}",
                "\t}",
                f"\tx, e := {inner}(v, path)",
                "\tif e != nil {",
                "\t\tif e.Path == path {",
                f"\t\t\treturn zero, &revlCodecErr{{path, {q(expected)}, e.Found}}",
                "\t\t}", "\t\treturn zero, e", "\t}",
                f"\treturn {gt}{{Value: x, Ok: true}}, nil"]
    elif head == "List" and len(args) == 1:
        inner = f"revlDec_{mangle(args[0])}"
        out += ["\txs, ok := v.([]any)", "\tif !ok {",
                f"\t\treturn zero, revlCodecFail(path, {q(t)}, v)", "\t}",
                f"\tout := make({gt}, 0, len(xs))",
                "\tfor i, item := range xs {",
                f"\t\tx, e := {inner}(item, path+\"[\"+strconv.Itoa(i)+\"]\")",
                "\t\tif e != nil {", "\t\t\treturn zero, e", "\t\t}",
                "\t\tout = append(out, x)", "\t}", "\treturn out, nil"]
    elif head == "Map" and len(args) == 2:
        inner = f"revlDec_{mangle(args[1])}"
        out += ["\tm, ok := revlCodecObject(v)", "\tif !ok {",
                f"\t\treturn zero, revlCodecFail(path, {q(t)}, v)", "\t}",
                f"\tout := make({gt}, len(m))",
                "\tfor _, k := range revlCodecKeys(m) {",
                f"\t\tx, e := {inner}(m[k], path+\".\"+k)",
                "\t\tif e != nil {", "\t\t\treturn zero, e", "\t\t}",
                "\t\tout[k] = x", "\t}", "\treturn out, nil"]
    elif (types.get(t) or {}).get("kind") == "record":
        fields = types[t].get("fields") or {}
        closed = f"no such member ({t} is closed)"
        out += ["\tm, ok := revlCodecObject(v)", "\tif !ok {",
                f"\t\treturn zero, revlCodecFail(path, {q(t)}, v)", "\t}",
                "\tfor _, k := range revlCodecKeys(m) {", "\t\tswitch k {"]
        if fields:
            out.append("\t\tcase " + ", ".join(q(f) for f in fields) + ":")
        out += ["\t\tdefault:",
                f"\t\t\treturn zero, &revlCodecErr{{path + \".\" + k, {q(closed)}, revlJSONKind(m[k])}}",
                "\t\t}", "\t}", f"\tvar out {gt}"]
        for field, ftype in fields.items():
            fpath = f'path + {q("." + field)}'
            out += ["\t{", f"\t\titem, ok := m[{q(field)}]", "\t\tif !ok {"]
            if split_type(ftype)[0] == "Opt":
                out.append("\t\t\titem = revlCodecMissing")
            else:
                out.append(f"\t\t\treturn zero, &revlCodecErr{{{fpath}, {q(ftype)}, \"missing\"}}")
            out += ["\t\t}",
                    f"\t\tx, e := revlDec_{mangle(ftype)}(item, {fpath})",
                    "\t\tif e != nil {", "\t\t\treturn zero, e", "\t\t}",
                    f"\t\tout.{_v3_field_ident(field)} = x", "\t}"]
        out.append("\treturn out, nil")
    elif (types.get(t) or {}).get("kind") == "variant":
        spec = types[t]
        gname = _v3_ident(t, "type name")
        expected = variant_expected(t, spec)
        out += ["\tm, ok := revlCodecObject(v)", "\tif !ok {",
                f"\t\treturn zero, revlCodecFail(path, {q(expected)}, v)", "\t}",
                '\ttagv, ok := m["tag"]', "\tif !ok {",
                f"\t\treturn zero, &revlCodecErr{{path + \".tag\", {q(expected)}, \"missing\"}}",
                "\t}", "\ttag, isStr := tagv.(string)", "\tif !isStr {",
                f"\t\treturn zero, &revlCodecErr{{path + \".tag\", {q(expected)}, revlJSONKind(tagv)}}",
                "\t}", "\tswitch tag {"]
        for case in spec.get("cases") or []:
            cname = case.get("name")
            payload = case.get("payload")
            closed = f"no such member ({t}.{cname} is closed)"
            allowed = '"tag", "value"' if payload else '"tag"'
            out += [f"\tcase {q(cname)}:",
                    "\t\tfor _, k := range revlCodecKeys(m) {",
                    "\t\t\tswitch k {", f"\t\t\tcase {allowed}:", "\t\t\tdefault:",
                    f"\t\t\t\treturn zero, &revlCodecErr{{path + \".\" + k, {q(closed)}, revlJSONKind(m[k])}}",
                    "\t\t\t}", "\t\t}"]
            if payload:
                out += ['\t\tpv, ok := m["value"]', "\t\tif !ok {",
                        f"\t\t\treturn zero, &revlCodecErr{{path + \".value\", {q(payload)}, \"missing\"}}",
                        "\t\t}",
                        f"\t\tx, e := revlDec_{mangle(payload)}(pv, path+\".value\")",
                        "\t\tif e != nil {", "\t\t\treturn zero, e", "\t\t}",
                        f"\t\treturn {gname}{cname}{{Value: x}}, nil"]
            else:
                out.append(f"\t\treturn {gname}{cname}{{}}, nil")
        out += ["\t}",
                f"\treturn zero, &revlCodecErr{{path + \".tag\", {q(expected)}, \"unknown case\"}}"]
    else:
        raise EmitError(
            f"`decode` of a type that reaches `{t}` is not available on go: "
            f"`{t}` has no JSON codec on this tier")
    out += ["}", ""]
    return out


def _go_codec_encoder(t: str, types: dict) -> list[str]:
    from revl.codec_plan import mangle, split_type
    gt = _go_v3_type(t, types)
    name = f"revlEnc_{mangle(t)}"
    head, args = split_type(t)
    q = _go_string
    out = [f"func {name}(x {gt}) any {{"]
    if t in ("Str", "Int", "Float", "Bool"):
        out.append("\treturn x")
    elif t == "Bytes":
        out.append("\treturn base64.StdEncoding.EncodeToString(x)")
    elif head == "Opt" and len(args) == 1:
        out += ["\tif !x.Ok {", "\t\treturn nil", "\t}",
                f"\treturn revlEnc_{mangle(args[0])}(x.Value)"]
    elif head == "List" and len(args) == 1:
        out += ["\tout := make([]any, 0, len(x))", "\tfor _, item := range x {",
                f"\t\tout = append(out, revlEnc_{mangle(args[0])}(item))", "\t}",
                "\treturn out"]
    elif head == "Map" and len(args) == 2:
        out += ["\tout := make(map[string]any, len(x))", "\tfor k, item := range x {",
                f"\t\tout[k] = revlEnc_{mangle(args[1])}(item)", "\t}",
                "\treturn out"]
    elif (types.get(t) or {}).get("kind") == "record":
        fields = types[t].get("fields") or {}
        keys = ", ".join(q(f) for f in fields)
        out.append(f"\treturn &revlJSONObject{{keys: []string{{{keys}}}, vals: map[string]any{{")
        for field, ftype in fields.items():
            out.append(f"\t\t{q(field)}: revlEnc_{mangle(ftype)}(x.{_v3_field_ident(field)}),")
        out.append("\t}}")
    elif (types.get(t) or {}).get("kind") == "variant":
        gname = _v3_ident(t, "type name")
        out.append("\tswitch c := x.(type) {")
        for case in types[t].get("cases") or []:
            cname = case.get("name")
            payload = case.get("payload")
            out.append(f"\tcase {gname}{cname}:")
            if payload:
                out.append(
                    f"\t\treturn &revlJSONObject{{keys: []string{{\"tag\", \"value\"}}, "
                    f"vals: map[string]any{{\"tag\": {q(cname)}, "
                    f"\"value\": revlEnc_{mangle(payload)}(c.Value)}}}}")
            else:
                out.append(
                    f"\t\treturn &revlJSONObject{{keys: []string{{\"tag\"}}, "
                    f"vals: map[string]any{{\"tag\": {q(cname)}}}}}")
        out += ["\t}", f"\tpanic({q('encode: a value that is no case of ' + t)})"]
    else:
        raise EmitError(
            f"`encode` of a type that reaches `{t}` is not available on go: "
            f"`{t}` has no JSON codec on this tier")
    out += ["}", ""]
    return out


def _go_codec_section(ir: dict, types: dict) -> list[str]:
    """The codec runtime and the per-type functions a document's `decode` and
    `encode` forms call, or nothing when it has none."""
    from revl.codec_plan import codec_nodes, decode_error_type, mangle, reach
    nodes = (codec_nodes(ir.get("functions")) + codec_nodes(ir.get("tests")))
    if not nodes:
        return []
    decode_roots = [n["type"] for n in nodes if n["kind"] == "decode"]
    encode_roots = [n["type"] for n in nodes if n["kind"] == "encode"]
    out = [_GO_CODEC_RUNTIME]
    if decode_roots:
        err_type = decode_error_type(types)
        if err_type is None:
            raise EmitError("`decode` needs `DecodeError` from stdlib/json.rvl")
        gerr = _v3_ident(err_type, "type name")
        for t in reach(decode_roots, types):
            out.extend(_go_codec_decoder(t, types, gerr))
        for t in dict.fromkeys(decode_roots):
            gt = _go_v3_type(t, types)
            rt = f"RevlResult[{gt}, {gerr}]"
            out += [f"func revlDecode_{mangle(t)}(v any) {rt} {{",
                    f"\tx, e := revlDec_{mangle(t)}(v, \"$\")",
                    "\tif e != nil {",
                    f"\t\treturn {rt}{{ErrV: {gerr}{{Path: e.Path, "
                    "Expected: e.Expected, Found: e.Found}}",
                    "\t}", f"\treturn {rt}{{OkV: x, Ok: true}}", "}", ""]
    for t in reach(encode_roots, types):
        out.extend(_go_codec_encoder(t, types))
    return out


def _go_codec_imports(section: list[str]) -> list[str]:
    """The packages the codec section names (go refuses an unused import)."""
    text = "\n".join(section)
    return [f'\t"{path}"' for path, word in (
        ("bytes", "bytes."), ("encoding/base64", "base64."),
        ("encoding/json", "json."), ("math", "math."), ("sort", "sort."),
        ("strconv", "strconv.")) if word in text]


def _go_codec_call(node: dict, ctx) -> str:
    from revl.codec_plan import mangle
    if not _GO_CODEC_ACTIVE:
        raise EmitError(
            f"`{node['kind']}` is not available on go here: it runs in this "
            f"tier's fns and tests (docs/stdlib-json.md)")
    value = _go_v3_expr(node["value"], ctx,
                        "Any" if node["kind"] == "decode" else node["type"])
    if node["kind"] == "decode":
        return f"revlDecode_{mangle(node['type'])}({value})"
    return f"revlEnc_{mangle(node['type'])}({value})"


def emit(ir: dict, package: str = "emitted", package_name: str | None = None,
         record: bool = False) -> str:
    # Restore the per-emit component-tier globals on the way out so they never
    # leak into whatever runs next (see `_reset_v3_typed_component_state`).
    try:
        return _emit(ir, package, package_name, record)
    finally:
        _reset_v3_typed_component_state()


def _emit(ir: dict, package: str = "emitted", package_name: str | None = None,
          record: bool = False) -> str:
    # `package_name` is the conformance harness's per-case naming kwarg (the
    # same one the java tier takes); accept it as an alias for `package`.
    if package_name is not None:
        package = package_name
    ir = _dedup_colour_erased_poly_externs(ir)  # item 388, stage 6
    # item 322 Slice 1: `record=True` wires the witnessed teardown to a durable
    # WAL sink (the go host recording channel) so a crash BEFORE commit is
    # recoverable by `revl recover`. It is OFF by default and gated everywhere
    # it touches emission, so a non-recording program (every existing golden)
    # emits byte-identically; only a program emitted in record mode carries the
    # recording preamble and the per-descriptor `revlRecordTransactional` calls.
    global _RECORD_MODE
    _RECORD_MODE = record
    ver = ir.get("ir_version")
    if ver not in (1, 2, 3):
        raise EmitError("cordis-go backend targets ir_version 1, 2 or 3, got %r" % (ver,))
    _refuse_inadmissible_document(ir)
    _check_host_keys(ir)
    # issue #2009: is the host-map write journal READABLE in this document? Its
    # one reader on this tier is the R4 host-map half of `assert no_residue`,
    # and `assert no_residue` only exists inside a `lifecycle test`
    # (src/revl/lower.py:6150). Without one, nothing can ever consult the
    # journal, so a document that has no such reader emits byte-identically to
    # before the fold -- which is what the self-host byte-agreement oracle
    # (tests/test_selfhost_emit_go.py) pins.
    global _JOURNAL_MODE
    _JOURNAL_MODE = _journal_readable(ir)
    # Instance-parametric `spawn` (docs/design-v2-instances.md, phase 1) is an
    # acquisition inside a `let-effect` step (acquire.kind == "spawn"); it is
    # lowered below to a child-fiber plug on the real stc-go runtime. The old
    # `comp["spawn"]/["instance"]` reject shape never matched the frozen IR
    # (spawn is a step's acquire, not a component key), so it was inert; it is
    # removed now that the lowering exists.

    # ir_version-3 routing:
    #   * No component, or a top-level pure declaration (functions / types /
    #     externs / tests) beside none but INCIDENTAL components -> the pure
    #     typed-core path (`_emit_v3_go`): ordinary Go, no stc runtime (the
    #     v3_* fixtures, and the pure-fn / record / ADT / test corpus cases
    #     whose component is incidental).
    #   * A top-level pure declaration beside an OBSERVABLE component -> the
    #     combined path (`_emit_v3_combined`): both, in one package. Before
    #     issue #1321 there was no such arm and the document took the pure
    #     path, which renders none of the components it routes past.
    #   * A component and NOTHING top-level -> a live stc-go component whose
    #     method/step bodies use v3 expressions; the stc-go path below renders
    #     them with the converged expression renderer.
    has_top_level = bool(ir.get("functions") or ir.get("types")
                         or ir.get("externs") or ir.get("tests"))
    has_lifecycle = any(t.get("lifecycle") for t in (ir.get("tests") or []))
    # a `spawn` needs the stdctx import too: revlSpawn* waits for the child
    # fiber to be Active before returning the handle (see _emit_spawn_support).
    has_spawn = _spawn_targets(ir) and any(
        comp.get("body") or comp.get("provides") for comp in ir.get("components", []))
    if has_lifecycle and not ir.get("components"):
        raise EmitError(
            "a lifecycle test drives components over a live stc-go runtime, "
            "but this document declares no components — there is nothing to "
            "load or assert no residue over"
        )
    # item 130: the pure path DROPS the components it routes past — that is the
    # point for a document whose component is incidental to a record or pure-fn
    # corpus case. It is NOT acceptable for a stream, whose whole contract is a
    # live subscription with a bracket: a dropped stream component would emit a
    # program that silently never subscribes. So a document that holds a stream
    # is diverted to the live stc-go path below, which keeps the component AND
    # materializes its record types. Reached routinely from Slice 5, where the
    # event's record declaration is what puts a `types` entry in the document in
    # the first place, so a typed-event program would otherwise route to the
    # pure path and compile to a bare struct.
    holds_stream = _document_holds_stream(ir)
    if ver == 3 and holds_stream:
        # ... and the live path has a drop of its own in the other direction,
        # which the diversion must not spend silently (see the helper).
        _refuse_stream_document_top_level(ir)
    if (ver == 3 and not holds_stream
            and (not ir.get("components")
                 or (has_top_level and not has_lifecycle))):
        # A `lifecycle test` is a script over a live composition, so the
        # document must stay on the stc-go runtime path even though it also
        # carries top-level `test` blocks (FR-5); the pure path would drop the
        # components and refuse the lifecycle steps.
        if any(_component_is_observable(comp)
               for comp in (ir.get("components") or [])):
            # ... and the pure path drops every component it routes past,
            # which is only acceptable while the component is incidental
            # (issue #721). A component with a method body or an activation
            # step is not: dropping it answers with a module whose routes are
            # simply absent. Carry the document on the combined renderer
            # instead: the typed-core tier and the live stc-go components in
            # one package, which the placement path has emitted since commit
            # 141aa7e3d and `emit` never learned about (issue #1321).
            return _emit_v3_combined(ir, package, placement=False)
        return _emit_v3_go(ir, package)
    if (ver == 3 and not holds_stream and has_lifecycle
            and ir.get("components") and ir.get("functions")):
        # A `lifecycle test` keeps the document on a live renderer, but the
        # live stc-go path below renders types, externs and components and
        # never the module `fn`s, so a provide method or activation step that
        # calls one did not build ("undefined: double", issue #1669). The
        # combined renderer carries the pure tier's functions, their runtime
        # preambles and the lifecycle tests in one package, so a document that
        # declares a module fn takes it instead.
        return _emit_v3_combined(ir, package, placement=False)

    global _V3_MODE, _V3_TYPES, _V3_TYPED_COMPONENTS
    global _COMP_NEEDS_STDLIB, _COMP_NEEDS_MAP, _COMP_NEEDS_PARSE_INT
    global _COMP_NEEDS_STRCONV, _COMP_NEEDS_OVERFLOW32, _COMP_NEEDS_OVERFLOW
    global _COMP_NEEDS_ARITH32
    global _COMP_NEEDS_FLOAT_DIV, _COMP_NEEDS_FLOAT_REM, _COMP_NEEDS_EQ
    global _COMP_NEEDS_TIMER, _TIMER_COUNTER, _STREAM_ITER_COUNTER
    global _WITNESSED_EXTERNS, _COMP_NEEDS_TEARDOWN, _WITNESSED_COUNTER
    global _COMPENSATED_EXTERNS
    global _COMP_NEEDS_DECLARED
    global _COMP_NEEDS_METHOD_WITNESSED, _FN_RET, _COMP_NEEDS_STREAM
    global _COMP_NEEDS_STREAM_EVENT, _COMP_NEEDS_STREAM_DRAIN
    global _SECRET_MODE
    _SECRET_MODE = _declares_secret(ir)
    _COMP_NEEDS_TIMER = False
    _TIMER_COUNTER = 0
    _STREAM_ITER_COUNTER = 0
    _COMP_NEEDS_STREAM = False
    _COMP_NEEDS_STREAM_EVENT = False
    _COMP_NEEDS_STREAM_DRAIN = False
    # item 243/247: witnessed externs by name, for this document's component
    # steps (see `_witnessed_extern`); empty for a document with none, so
    # every existing v1/v2 golden emits exactly as before.
    _WITNESSED_EXTERNS = {
        ext["name"]: ext for ext in (ir.get("externs") or [])
        if ext.get("class") == "witnessed"
    }
    _COMPENSATED_EXTERNS = _compensated_table(ir.get("externs") or [])
    _set_ui_facts(ir)
    # item 320: declared return types of every top-level fn and extern, so a
    # value-typed `let x = effect <fn call>` bracket acquisition can be
    # declared by its ACTUAL return type instead of `*T`. Empty for a document
    # with no such acquisition, so existing goldens are untouched.
    _FN_RET = {}
    for _fn in (ir.get("functions") or []):
        if _fn.get("name"):
            _FN_RET[_fn["name"]] = _fn.get("returns")
    for _ext in (ir.get("externs") or []):
        if _ext.get("name"):
            _FN_RET[_ext["name"]] = _ext.get("returns")
    _COMP_NEEDS_TEARDOWN = False
    _COMP_NEEDS_METHOD_WITNESSED = False
    _COMP_NEEDS_DECLARED = False
    global _COMP_NEEDS_JOURNAL
    _COMP_NEEDS_JOURNAL = False
    _WITNESSED_COUNTER = 0
    # item 102: a lifecycle test's `advance` step drives the clock coeffect
    # (RevlClockAdvance / RevlClockReset), which lives in the timer preamble.
    # The timer components in scope normally flag it, but an `advance` alone is
    # enough to require it — pull the preamble in regardless.
    if any(
        s.get("step") == "advance"
        for t in (ir.get("tests") or []) if t.get("lifecycle")
        for s in (t.get("body") or [])
    ):
        _COMP_NEEDS_TIMER = True
    _V3_MODE = (ver == 3)
    # item 139: a v3 document reaching emit()'s live stc-go path may declare
    # record/ADT types that a component's provide method takes or returns (a
    # `provide s { fn make(n, a) -> Person { ... } }` over a live composition,
    # kept here — not routed to the pure typed-core path — by a lifecycle test
    # driving it). Materialize those types as Go structs/sealed interfaces in
    # this same package and put the component/method renderer in typed-core
    # mode, so record literals, field access, ADT construction and `match`
    # lower against them exactly as they do in the placement path — instead of
    # the v1/v2 "record is not lowerable in the stc-go component world" refusal.
    # v1/v2 documents (and v3 documents with no declared types) leave the flag
    # off, so their output stays byte-identical to the frozen scenarios.
    _V3_TYPES = (ir.get("types") or {}) if ver == 3 else {}
    _V3_TYPED_COMPONENTS = bool(_V3_TYPES)
    _COMP_NEEDS_STDLIB = False
    _COMP_NEEDS_MAP = False
    _COMP_NEEDS_PARSE_INT = False
    _COMP_NEEDS_STRCONV = False
    _COMP_NEEDS_OVERFLOW32 = False
    _COMP_NEEDS_ARITH32 = False
    _COMP_NEEDS_OVERFLOW = False
    _COMP_NEEDS_FLOAT_DIV = False
    _COMP_NEEDS_FLOAT_REM = False
    _COMP_NEEDS_EQ = False

    # Emit the body first so `_COMP_NEEDS_STDLIB` settles before the import
    # block and preamble are assembled. For ir_version 1/2 no v3 feature is
    # exercised, so the flag stays False and the output is byte-identical to
    # the frozen scenarios.
    body: list[str] = []
    if _V3_TYPES:
        # the declared typed-core types come first, so the component impls and
        # lifecycle tests below reference already-declared structs/interfaces.
        body.extend(_emit_v3_go_types(_V3_TYPES))
    # Top-level `extern` declarations reachable from a live component's body
    # (item 243: a `witnessed[caps] fn ... undo ...`, plus whatever `pure`
    # extern its declared undo calls). `_emit_v3_go` already renders extern
    # bodies for the pure typed-core path; this document instead carries a
    # component AND a lifecycle test (or, for a compensation-only v1/v2
    # document, no top-level externs at all — this block is then a no-op),
    # so it stays on THIS path (see the ir_version-3 routing above) and would
    # otherwise never see its extern bodies emitted at all. Additive and
    # gated on `externs` being non-empty: a v1/v2 document never declares
    # one (confirmed byte-identical for every existing golden).
    externs = ir.get("externs") or []
    extern_ctx = _V3GoCtx(_V3_TYPES, ir.get("functions") or [], externs)
    if externs:
        body.extend(_emit_v3_go_externs(externs, extern_ctx, journal=_RECORD_MODE))
    body.extend(_emit_services(ir.get("services", {})))
    _emit_keys(ir, body)
    _emit_realm_helper(ir, body)
    for comp in ir.get("components", []):
        _emit_component(comp, ir.get("services", {}), body)
    _emit_load_helpers(ir, body)
    _emit_spawn_support(ir, body)
    _emit_stc_lifecycle_tests(ir, body)

    # An extern's Result-typed return (every witnessed extern's declared
    # shape) needs the sealed-interface preamble; scanning the rendered body
    # (mirrors `_emit_v3_go`'s own `used_result` detection) catches it
    # wherever it appears — the extern's own signature or a component step's
    # `RevlOk[...]` type assertion (`_emit_witnessed_step`) — without having
    # to enumerate every producing site by hand.
    body_blob = "\n".join(body)
    needs_result_preamble = any(
        t in body_blob for t in ("RevlResult[", "RevlOk[", "RevlErr["))

    out: list[str] = []
    out.append("// Code generated by backends/go/emit.py — DO NOT EDIT.")
    out.append("// revl -> cordis-go, targeting github.com/0xdenny218/stc-go.")
    out.append("package %s" % package)
    out.append("")
    out.append("import (")
    out.append('\t"fmt"')
    out.append('\t"sync"')
    if has_lifecycle or has_spawn:
        out.append('\tstdctx "context"')
    if has_lifecycle:
        out.append('\t"reflect"')
        out.append('\t"testing"')
        out.append('\t"time"')
    if _SECRET_MODE and not has_lifecycle:
        # item 421 F6(e): revlRememberSecret walks a declared value with
        # reflect, so a container's leaves register beside its own faces (Go
        # rejects a repeated import, hence the guard).
        out.append('\t"reflect"')
    if _COMP_NEEDS_EQ and not has_lifecycle and not _SECRET_MODE:
        out.append('\t"reflect"')
    if _COMP_NEEDS_STDLIB:
        out.append('\t"strings"')
        out.append('\t"unicode/utf8"')
    if _SECRET_MODE and not _COMP_NEEDS_STDLIB:
        # item 421 F6: the confidentiality funnel's exact-match replace.
        # (`slices` is imported unconditionally below; Go rejects a repeat.)
        out.append('\t"strings"')
    if _COMP_NEEDS_TEARDOWN:
        # `runCompensationPhase`'s budget/deadline (`time` — already imported
        # above when `has_lifecycle`, so guarded to keep Go's single-import
        # rule), the two `REVL_COMPENSATION_*_MS` env reads (`os`, `strconv`).
        if not has_lifecycle:
            out.append('\t"time"')
        out.append('\t"os"')
        out.append('\t"strconv"')
    if _COMP_NEEDS_FLOAT_REM:
        # `math.Mod` for a Float `%` in a method body; nothing else on this
        # tier imports `math`, and Go rejects a repeated import.
        out.append('\t"math"')
    if "revldebug." in body_blob:
        # issue #2481: a recovered panic carries the go stack
        out.append(_GO_DEBUG_IMPORT)
    if _COMP_NEEDS_STRCONV and not _COMP_NEEDS_TEARDOWN:
        # Int.to_str renders through strconv.FormatInt (item 434 (f)); the
        # teardown block above already imports strconv when it is present, and
        # Go rejects the same path twice.
        out.append('\t"strconv"')
    # The host runtime's Map.Keys and _V3_MAP_PREAMBLE's revlMapKeys both sort
    # with slices.Sort (item 434 (h)); the host runtime is unconditional on
    # this tier, so the import is too.
    out.append('\t"slices"')
    if (_RECORD_MODE and _COMP_NEEDS_TEARDOWN) or _COMP_NEEDS_STREAM_EVENT or _SECRET_MODE:
        # item 322 Slice 1: the durable WAL sink marshals records with
        # encoding/json ("os" is already pulled in by the teardown block above).
        # item 130 Slice 5: a typed-event handler decodes the delivered item and
        # validates it against the derived schema with encoding/json too (Go
        # rejects a repeated import, so the two producers share this one line).
        # item 421 F6(d): the secret registry derives the escaped face a sink
        # renders a value with from `json.Marshal` itself, so the same import is
        # needed whenever a marking is declared.
        out.append('\t"encoding/json"')
    # packages a @go extern body hoisted via `//revl:import` (issue #2457),
    # each once: Go rejects a path this block already imports
    imported = set(out[out.index("import ("):])
    _go_refuse_extern_alias_clash(
        out[out.index("import (") + 1:] + ['\tstc "github.com/0xdenny218/stc-go"'],
        extern_ctx)
    for import_spec in sorted(extern_ctx.extern_imports):
        if f"\t{import_spec}" not in imported:
            out.append(f"\t{import_spec}")
    out.append("")
    out.append('\tstc "github.com/0xdenny218/stc-go"')
    out.append(")")
    out.append("")
    out.append("var _ = fmt.Sprintf")
    out.append("")
    out.append(_host_runtime())
    if _COMP_NEEDS_STDLIB:
        out.append(_V3_STDLIB_PREAMBLE)
    if _COMP_NEEDS_MAP or _COMP_NEEDS_PARSE_INT:
        # revlMapGet / revlParseInt answer a RevlOpt, so the Opt preamble
        # comes first.
        out.append(_V3_OPT_PREAMBLE)
    if _COMP_NEEDS_MAP:
        out.append(_V3_MAP_PREAMBLE)
    if _COMP_NEEDS_PARSE_INT:
        out.append(_V3_PARSE_INT_HELPER)
    if _COMP_NEEDS_OVERFLOW32:
        # `Int.to_int32` in a method body: the same checked narrow the pure
        # typed-core path emits off `ctx.needs_overflow32` (issue #1347).
        if _COMP_NEEDS_ARITH32:
            # Int32 `+ - *` or unary minus in a method body (issue #2262)
            out.append(_V3_ARITH32_HELPER)
        out.append(_V3_OVERFLOW32_HELPER)
    if _COMP_NEEDS_OVERFLOW:
        # `Int` unary minus in a method body: the same checked subtraction the
        # pure typed-core path emits off `ctx.needs_overflow` (issue #2198).
        out.append(_V3_OVERFLOW_HELPER)
        out.append("")
    if _COMP_NEEDS_FLOAT_DIV:
        # true division in a method body (issue #2198)
        out.append(_REVL_DIV_HELPER)
        out.append("")
    if _COMP_NEEDS_EQ and not has_lifecycle:
        # structural equality in a method body; the lifecycle-test preamble
        # already defines `revlEq`
        out.append("func revlEq(a, b any) bool { return reflect.DeepEqual(a, b) }")
        out.append("")
    if needs_result_preamble:
        # component tier keeps the sealed interface (see _COMP_RESULT_PREAMBLE):
        # witnessed `@go` externs hand-construct RevlOk/RevlErr.
        out.append(_COMP_RESULT_PREAMBLE)
    if _COMP_NEEDS_TEARDOWN:
        out.append(_teardown_preamble(_COMP_NEEDS_METHOD_WITNESSED))
        if _COMP_NEEDS_DECLARED:
            out.append(_REVL_DECLARED)
        if _COMP_NEEDS_UI:
            out.append(_REVL_UI_TRANSACTION)
        if _RECORD_MODE:
            out.append(_RECORD_PREAMBLE)
    if _COMP_NEEDS_TIMER:
        out.append(_TIMER_PREAMBLE)
    if _COMP_NEEDS_STREAM:
        out.append(_STREAM_PREAMBLE)
    if _COMP_NEEDS_STREAM_DRAIN:
        out.append(_STREAM_DRAIN_PREAMBLE)
    if _COMP_NEEDS_STREAM_EVENT:
        out.append(_STREAM_EVENT_PREAMBLE)

    out.extend(body)

    out.extend(_emit_host_stubs(ir))

    return _drop_unused_time_import("\n".join(out) + "\n")


# ==========================================================================
# interop bridge (docs/interop-bridge.md §3): generated per-service proxy +
# stub-dispatch, so a cordis-go process can consume/serve a cross-process key.
# cordis-go services are static Go interfaces, so this is codegen (a
# runtime-generic proxy is impossible in Go, unlike py attribute access) — the
# same shape backends/rust/emit.py::_emit_bridge takes for cordis-rs traits.
#
# This block is ADDITIVE and self-contained: it is emitted into a SEPARATE Go
# file (`bridge_gen.go`) alongside the ordinary module (`gen.go`, from emit()),
# so the v1/v2 module output stays byte-identical (conformance never sees it).
# The canonical wire encoding matches backends/python/bridge.py exactly: scalars
# / lists / records / Opt cross as plain JSON, ADT / Result cases as
# {"$kind","$value"}. --------------------------------------------------------


def _go_result_inner(rtype: str):
    """`Result[T, E]` -> (T_go, E_go), else None."""
    t = str(rtype).strip()
    if t.startswith("Result[") and t.endswith("]"):
        ok, err = _v3_split_generic(t[7:-1])
        return _go_type(ok), _go_type(err)
    return None


def _go_opt_inner(rtype: str):
    """`Opt[T]` -> T_go, else None."""
    t = str(rtype).strip()
    if t.startswith("Opt[") and t.endswith("]"):
        return _go_type(t[4:-1])
    return None


def _go_bridge_arg_expr(param) -> str:
    """A proxy method argument as an `any` for the wire args list. Scalars,
    lists, maps, records and Opt (`*T`, nil==null) json.Marshal canonically, so
    the local name is passed straight through — matching python's plain-JSON
    encoding for those shapes. A v3 typed-core variant (or a container of one)
    needs its generated `_revlEncode<Variant>` to reach the canonical
    {"$kind","$value"} wire shape (records cross as plain JSON via their
    json-tagged exported fields)."""
    t = str(param["type"]).strip()
    local = _safe_local(param["name"])
    enc = _bridge_encode_expr(t, local)
    return enc if enc is not None else local


def _v3_declared_variant(t) -> str | None:
    """`t` (a surface type name) when it is a variant declared in the current
    document, else None."""
    t = str(t).strip()
    if t in _V3_TYPES and _V3_TYPES[t].get("kind") == "variant":
        return t
    return None


def _revl_encode_fn(t) -> str:
    return "_revlEncode%s" % _v3_ident(str(t).strip(), "type name")


def _revl_decode_fn(t) -> str:
    return "_revlDecode%s" % _v3_ident(str(t).strip(), "type name")


def _bridge_encode_expr(revl_type, expr) -> str | None:
    """None when `expr` (of static revl type) is already canonical on the wire
    (json marshals it correctly); else the Go expression encoding it. Recurses
    through List/Opt so a container of variants reaches the canonical shapes
    (variants as {"$kind","$value"}, records as plain JSON)."""
    t = str(revl_type).strip()
    if _v3_declared_variant(t):
        return "%s(%s)" % (_revl_encode_fn(t), expr)
    if t.startswith("List[") and t.endswith("]"):
        inner = t[5:-1]
        enc = _bridge_encode_expr(inner, "_x")
        if enc is None:
            return None
        return ("func() []any { _in := %s; _out := make([]any, len(_in)); "
                "for _i, _x := range _in { _out[_i] = %s }; return _out }()"
                % (expr, enc))
    if t.startswith("Opt[") and t.endswith("]"):
        inner = t[4:-1]
        enc = _bridge_encode_expr(inner, "_o")
        if enc is None:
            return None
        return ("func() any { if %s == nil { return nil }; "
                "_o := *%s; return %s }()" % (expr, expr, enc))
    return None


def _bridge_decode_expr(revl_type, raw_expr) -> str | None:
    """None when the plain `var x T; json.Unmarshal(raw, &x)` statement form
    decodes correctly; else the Go expression decoding `raw_expr` (a
    json.RawMessage) into the static type. Recurses through List/Opt for
    containers of variants."""
    t = str(revl_type).strip()
    if _v3_declared_variant(t):
        return "%s(%s)" % (_revl_decode_fn(t), raw_expr)
    if t.startswith("List[") and t.endswith("]"):
        inner = t[5:-1]
        dec = _bridge_decode_expr(inner, "_e")
        if dec is None:
            return None
        return ("func() %s { var _r []json.RawMessage; "
                "_ = json.Unmarshal(%s, &_r); _out := make(%s, len(_r)); "
                "for _i, _e := range _r { _out[_i] = %s }; return _out }()"
                % (_go_type(t), raw_expr, _go_type(t), dec))
    if t.startswith("Opt[") and t.endswith("]"):
        inner = t[4:-1]
        dec = _bridge_decode_expr(inner, "_p")
        if dec is None:
            return None
        return ("func() %s { if len(%s) == 0 || string(%s) == \"null\" "
                "{ return nil }; _p := %s; return &_p }()"
                % (_go_type(t), raw_expr, raw_expr, dec))
    return None


def _emit_go_proxy_method(struct, mname, params, ret_revl, out):
    go_params = ", ".join(
        "%s %s" % (_safe_local(p["name"]), _go_type(p["type"])) for p in params)
    ret_sig = _go_return(ret_revl)
    sig = "func (p *%s) %s(%s)" % (struct, _camel(mname), go_params)
    if ret_sig:
        sig += " " + ret_sig
    out.append(sig + " {")
    argvec = ", ".join(_go_bridge_arg_expr(p) for p in params)
    out.append('\t_v, _err := p.client.Call(p.key, %s, []any{%s})'
               % (_go_string(mname), argvec))
    out.append("\tif _err != nil {")
    out.append("\t\tpanic(_err)")
    out.append("\t}")
    out.append("\t_ = _v")
    _emit_go_proxy_decode(ret_revl, out)
    out.append("}")
    out.append("")


def _emit_go_proxy_decode(ret_revl, out):
    """Decode the reply `_v` (json.RawMessage) into the method's Go return.

    v3 typed-core: a user ADT reply (or one nested in Opt/Result) decodes via
    the generated `_revlDecode<Variant>` from its canonical {"$kind","$value"}
    wire shape; records decode via json.Unmarshal on their json-tagged
    exported fields."""
    if ret_revl is None or str(ret_revl).strip() in ("", "Unit"):
        return  # void
    result = _go_result_inner(str(ret_revl))
    if result is not None:
        ok_go, err_go = result
        ok_revl, err_revl = _v3_split_generic(str(ret_revl)[7:-1])
        out.append('\tvar _tag struct {')
        out.append('\t\tKind  string          `json:"$kind"`')
        out.append('\t\tValue json.RawMessage `json:"$value"`')
        out.append("\t}")
        out.append("\t_ = json.Unmarshal(_v, &_tag)")
        out.append('\tif _tag.Kind == "Ok" {')
        ok_dec = _bridge_decode_expr(ok_revl, "_tag.Value")
        if ok_dec is not None:
            out.append("\t\t_ok := %s" % ok_dec)
        else:
            out.append("\t\tvar _ok %s" % ok_go)
            out.append("\t\t_ = json.Unmarshal(_tag.Value, &_ok)")
        out.append("\t\tvar _zeroE %s" % err_go)
        out.append("\t\treturn _ok, _zeroE, true")
        out.append("\t}")
        out.append("\tvar _zeroT %s" % ok_go)
        err_dec = _bridge_decode_expr(err_revl, "_tag.Value")
        if err_dec is not None:
            out.append("\t_err2 := %s" % err_dec)
        else:
            out.append("\tvar _err2 %s" % err_go)
            out.append("\t_ = json.Unmarshal(_tag.Value, &_err2)")
        out.append("\treturn _zeroT, _err2, false")
        return
    opt = _go_opt_inner(str(ret_revl))
    if opt is not None:
        out.append('\tif len(_v) == 0 || string(_v) == "null" {')
        out.append("\t\tvar _zero %s" % opt)
        out.append("\t\treturn _zero, false")
        out.append("\t}")
        if _v3_declared_variant(opt):
            out.append("\t_d := %s(_v)" % _revl_decode_fn(opt))
            out.append("\treturn &_d, true")
        else:
            out.append("\tvar _r %s" % opt)
            out.append("\t_ = json.Unmarshal(_v, &_r)")
            out.append("\treturn _r, true")
        return
    dec = _bridge_decode_expr(str(ret_revl), "_v")
    if dec is not None:
        out.append("\t_r := %s" % dec)
        out.append("\treturn _r")
        return
    out.append("\tvar _r %s" % _go_type(ret_revl))
    out.append("\t_ = json.Unmarshal(_v, &_r)")
    out.append("\treturn _r")


def _emit_go_dispatch_encode(call, ret_revl, out):
    """Encode a stub method's return value to the reply `value` (an `any`)."""
    if ret_revl is None or str(ret_revl).strip() in ("", "Unit"):
        out.append("\t\t%s" % call)
        out.append("\t\treturn nil, nil")
        return
    result = _go_result_inner(str(ret_revl))
    if result is not None:
        ok_revl, err_revl = _v3_split_generic(str(ret_revl)[7:-1])
        out.append("\t\t_okv, _errv, _ok := %s" % call)
        out.append("\t\tif _ok {")
        ok_enc = _bridge_encode_expr(ok_revl, "_okv")
        out.append('\t\t\treturn map[string]any{"$kind": "Ok", "$value": %s}, nil'
                   % (ok_enc if ok_enc is not None else "_okv"))
        out.append("\t\t}")
        err_enc = _bridge_encode_expr(err_revl, "_errv")
        out.append('\t\treturn map[string]any{"$kind": "Err", "$value": %s}, nil'
                   % (err_enc if err_enc is not None else "_errv"))
        return
    opt = _go_opt_inner(str(ret_revl))
    if opt is not None:
        out.append("\t\t_v, _ok := %s" % call)
        out.append("\t\tif !_ok {")
        out.append("\t\t\treturn nil, nil")
        out.append("\t\t}")
        if _v3_declared_variant(opt):
            out.append("\t\treturn %s(*_v), nil" % _revl_encode_fn(opt))
        else:
            out.append("\t\treturn _v, nil")
        return
    enc = _bridge_encode_expr(str(ret_revl), call)
    if enc is not None:
        out.append("\t\treturn %s, nil" % enc)
        return
    out.append("\t\treturn %s, nil" % call)


def _emit_go_dispatch(sname, methods, out):
    cs = _camel(sname)
    out.append("func _revlDispatch%s(svc %s, method string, "
               "args []json.RawMessage) (any, error) {" % (cs, cs))
    out.append("\tswitch method {")
    for mname, m in methods.items():
        params = m.get("params", []) or []
        out.append("\tcase %s:" % _go_string(mname))
        for i, p in enumerate(params):
            dec = _bridge_decode_expr(str(p["type"]), "_revlArg(args, %d)" % i)
            if dec is not None:
                out.append("\t\ta%d := %s" % (i, dec))
            else:
                out.append("\t\tvar a%d %s" % (i, _go_type(p["type"])))
                # issue #1559: an argument the declared type cannot hold is an
                # error, never the zero value (a string "41" read as 0).
                out.append("\t\tif err := json.Unmarshal(_revlArg(args, %d), &a%d); err != nil {" % (i, i))
                out.append('\t\t\treturn nil, fmt.Errorf("argument %d of %s.%s: %%v", err)'
                           % (i, sname, mname))
                out.append("\t\t}")
        call = "svc.%s(%s)" % (_camel(mname),
                               ", ".join("a%d" % i for i in range(len(params))))
        _emit_go_dispatch_encode(call, m.get("returns"), out)
    out.append("\t}")
    out.append('\treturn nil, fmt.Errorf("method %%q is not exported for '
               'service %s", method)' % sname)
    out.append("}")
    out.append("")


def _emit_v3_bridge_helpers(types: dict) -> list[str]:
    """Per-variant `_revlEncode<Variant>` / `_revlDecode<Variant>` for the
    bridge: the canonical ADT wire shape {"$kind", "$value"} (the same
    encoding backends/python/bridge.py uses), mirroring how the v3 tier
    represents variants (sealed interface + case structs). Records need no
    helpers — their placement-mode json-tagged exported fields marshal
    canonically. Payloads recurse through `_bridge_encode_expr` /
    `_bridge_decode_expr` so a variant payload nested in List/Opt also
    round-trips."""
    out: list[str] = []
    for name, spec in (types or {}).items():
        if spec.get("kind") != "variant":
            continue
        if spec.get("params"):
            # issue #2471: the codecs below are per declared type, and a
            # generic variant has one wire shape per instantiation; refused by
            # name rather than emitted as a package that does not build
            raise EmitError(
                f"bridge: type '{name}[{', '.join(spec['params'])}]' is not "
                "lowerable on the go placement bridge - a generic variant has "
                "no {\"$kind\", \"$value\"} wire codec on this tier yet")
        gname = _v3_ident(name, "type name")
        enc = _revl_encode_fn(name)
        dec = _revl_decode_fn(name)
        out.append("// %s encodes a %s to the canonical ADT wire shape" % (enc, gname))
        out.append('// ({"$kind", "$value"} — docs/interop-bridge.md §3).')
        out.append("func %s(v %s) any {" % (enc, gname))
        out.append("\tswitch c := v.(type) {")
        for case in spec.get("cases") or []:
            cname = case.get("name")
            cstruct = "%s%s" % (gname, cname)
            payload = case.get("payload")
            if payload is None:
                out.append("\tcase %s:" % cstruct)
                out.append('\t\treturn map[string]any{"$kind": %s}' % _go_string(cname))
                continue
            pv = _bridge_encode_expr(str(payload), "c.Value")
            out.append("\tcase %s:" % cstruct)
            out.append('\t\treturn map[string]any{"$kind": %s, "$value": %s}'
                       % (_go_string(cname), pv if pv is not None else "c.Value"))
        out.append("\t}")
        out.append('\tpanic("revl: unhandled %s case in bridge encode")' % gname)
        out.append("}")
        out.append("")
        out.append("func %s(raw json.RawMessage) %s {" % (dec, gname))
        out.append("\tvar _tag struct {")
        out.append('\t\tKind  string          `json:"$kind"`')
        out.append('\t\tValue json.RawMessage `json:"$value"`')
        out.append("\t}")
        out.append("\t_ = json.Unmarshal(raw, &_tag)")
        out.append("\tswitch _tag.Kind {")
        for case in spec.get("cases") or []:
            cname = case.get("name")
            cstruct = "%s%s" % (gname, cname)
            payload = case.get("payload")
            out.append("\tcase %s:" % _go_string(cname))
            if payload is None:
                out.append("\t\treturn %s{}" % cstruct)
                continue
            pv = _bridge_decode_expr(str(payload), "_tag.Value")
            if pv is not None:
                out.append("\t\treturn %s{Value: %s}" % (cstruct, pv))
            else:
                out.append("\t\tvar _p %s" % _go_type(payload))
                out.append("\t\t_ = json.Unmarshal(_tag.Value, &_p)")
                out.append("\t\treturn %s{Value: _p}" % cstruct)
        out.append("\t}")
        out.append('\tpanic("revl: unknown %s case in bridge decode: " + _tag.Kind)' % gname)
        out.append("}")
        out.append("")
    return out


def _emit_go_bridge(ir: dict) -> list[str]:
    """Emit the placement bridge for one composition: per-service proxy structs
    (consumer side) + stub dispatch (provider side), and the fixed-name entry
    points the runner (main.go) calls. Empty when the composition declares no
    services (nothing crosses)."""
    services = ir.get("services", {}) or {}
    components = ir.get("components", []) or []
    if not services:
        return []

    provided: dict[str, str] = {}   # key -> service, over provided keys
    seen: dict[str, str] = {}       # key -> service, over provided + required
    for comp in components:
        for key, svc in (comp.get("provides", {}) or {}).items():
            provided[key] = svc
            seen[key] = svc
        for key, svc in (comp.get("requires", {}) or {}).items():
            seen.setdefault(key, svc)

    out: list[str] = []
    for sname, sdef in services.items():
        methods = sdef.get("methods", {}) or {}
        struct = "%sProxy" % _camel(sname)
        # consumer-side proxy struct implementing the service interface
        out.append("// %s forwards %s calls to a remote stub over the bridge."
                   % (struct, _camel(sname)))
        out.append("type %s struct {" % struct)
        out.append("\tclient *bridge.Client")
        out.append("\tkey    string")
        out.append("}")
        out.append("")
        for mname, m in methods.items():
            _emit_go_proxy_method(struct, mname, m.get("params", []) or [],
                                  m.get("returns"), out)
        # provider-side dispatch (the declared method allowlist, G8)
        _emit_go_dispatch(sname, methods, out)

    # arg accessor: a missing positional arg decodes as JSON null.
    out.append("func _revlArg(args []json.RawMessage, i int) json.RawMessage {")
    out.append("\tif i < len(args) {")
    out.append("\t\treturn args[i]")
    out.append("\t}")
    out.append('\treturn json.RawMessage("null")')
    out.append("}")
    out.append("")

    # key -> service name (over provided keys)
    out.append("// RevlServiceOf names the service a provided key exports.")
    out.append("func RevlServiceOf(key string) (string, bool) {")
    out.append("\tswitch key {")
    for key, svc in provided.items():
        out.append("\tcase %s:" % _go_string(key))
        out.append("\t\treturn %s, true" % _go_string(svc))
    out.append("\t}")
    out.append('\treturn "", false')
    out.append("}")
    out.append("")

    # no-residue proof: does `key` still resolve to a provider in ctx? The
    # once-mode runner (revl run --backend go --once) reads this after a full
    # LIFO teardown — a provided key whose provide-inverse ran must fail to
    # resolve. This is the go mirror of the py driver's reflect.store check
    # and the rust runner's reflect().services() check; stc-go has no public
    # provision enumeration, so the generated per-key switch is the honest
    # read (generality is codegen on this tier, exactly like the proxies).
    out.append("// RevlStillProvided reports whether `key` currently resolves to a")
    out.append("// service in ctx (the once-mode no-residue check).")
    out.append("func RevlStillProvided(ctx *stc.Context, key string) bool {")
    out.append("\tswitch key {")
    for key, svc in provided.items():
        cs = _camel(svc)
        out.append("\tcase %s:" % _go_string(key))
        out.append("\t\t_, err := stc.Service[%s](ctx, %s)" % (cs, _key_var(key)))
        out.append("\t\treturn err == nil")
    out.append("\t}")
    out.append("\treturn false")
    out.append("}")
    out.append("")

    # consumer: build a plugin that provides `key` via the right proxy. The
    # runner owns the *bridge.Client (so it can also Monitor the same socket).
    out.append("func _revlProxyComponent(pname string, k stc.Key, value any) "
               "stc.Component {")
    out.append("\treturn stc.Component{")
    out.append("\t\tName:    pname,")
    out.append("\t\tProvide: []stc.Key{k},")
    out.append("\t\tApply: func(ctx *stc.Context) (stc.Inverse, error) {")
    out.append("\t\t\treturn ctx.Provide(k, value)")
    out.append("\t\t},")
    out.append("\t}")
    out.append("}")
    out.append("")
    out.append("// RevlProxyComponent is a component that provides `key` with a proxy")
    out.append("// forwarding to the stub `client` is connected to.")
    out.append("func RevlProxyComponent(key, service string, client *bridge.Client) "
               "(stc.Component, bool) {")
    out.append("\tswitch key {")
    for key, svc in seen.items():
        struct = "%sProxy" % _camel(svc)
        out.append("\tcase %s:" % _go_string(key))
        out.append('\t\treturn _revlProxyComponent(%s, %s, &%s{client: client, key: key}), true'
                   % (_go_string(struct), _key_var(key), struct))
    out.append("\t}")
    out.append("\treturn stc.Component{}, false")
    out.append("}")
    out.append("")

    # provider/probe: resolve a provided key and dispatch to it. On a consumer
    # process the key resolves to the proxy; on a provider, to the real impl —
    # so this same entry point serves the seam AND drives probes.
    out.append("// RevlInvoke dispatches one call against the service currently")
    out.append("// providing `key` in ctx (a proxy or the local impl).")
    out.append("func RevlInvoke(ctx *stc.Context, key, method string, "
               "args []json.RawMessage) (any, error) {")
    out.append("\tswitch key {")
    for key, svc in provided.items():
        cs = _camel(svc)
        out.append("\tcase %s:" % _go_string(key))
        out.append("\t\tsvc, err := stc.Service[%s](ctx, %s)" % (cs, _key_var(key)))
        out.append("\t\tif err != nil {")
        out.append("\t\t\treturn nil, err")
        out.append("\t\t}")
        out.append("\t\treturn _revlDispatch%s(svc, method, args)" % cs)
    out.append("\t}")
    out.append('\treturn nil, fmt.Errorf("key %q is not provided by this process", key)')
    out.append("}")
    out.append("")

    # issue #1567: the context an ISOLATED provision is read through. A key a
    # component isolates (`isolate kv in realm("wa")`) is published in that
    # realm only, so `RevlInvoke(root, ..)` could neither serve nor probe it.
    # The runner picks the realm (the py tier's `resolve_key` order, off the
    # spec's `placements`); this hands back a child context bound to it, the
    # way `Load<Comp>` binds an isolating component. Every document emits it,
    # so the runner always links; one that isolates nothing answers false.
    realm_keys = sorted({key for comp in ir.get("components", [])
                         for key in (comp.get("isolate") or {}) if key in provided})
    out.append("// RevlRealmContext returns a child of ctx with `key` isolated in the")
    out.append("// named realm, so a provision placed there resolves through it.")
    out.append("func RevlRealmContext(ctx *stc.Context, key, realm string) (*stc.Context, bool) {")
    if realm_keys:
        out.append("	switch key {")
        for key in realm_keys:
            out.append("	case %s:" % _go_string(key))
            out.append("		child := ctx.Child()")
            out.append("		child.Isolate(%s, %s(realm))" % (_key_var(key), _realm_helper_name()))
            out.append("		return child, true")
        out.append("	}")
    out.append("	return nil, false")
    out.append("}")
    out.append("")

    # component name -> loaded Fiber, building typed config from the placement
    # spec's `config` object (keyed by PascalCase component name).
    out.append("// RevlLoad loads a component by name with config from the spec.")
    out.append("func RevlLoad(target *stc.Context, name string, "
               "config map[string]json.RawMessage) (*stc.Fiber, bool) {")
    out.append("\tswitch name {")
    for comp in components:
        cname = _camel(comp["name"])
        fields = comp.get("config") or []
        out.append("\tcase %s:" % _go_string(comp["name"]))
        if fields:
            out.append("\t\tcfg := Default%sConfig()" % cname)
            out.append("\t\tif _raw, _ok := config[%s]; _ok {" % _go_string(comp["name"]))
            out.append("\t\t\tvar _m map[string]json.RawMessage")
            out.append("\t\t\t_ = json.Unmarshal(_raw, &_m)")
            for f in fields:
                out.append("\t\t\tif _v, _ok := _m[%s]; _ok {" % _go_string(f["name"]))
                out.append("\t\t\t\t_ = json.Unmarshal(_v, &cfg.%s)" % _camel(f["name"]))
                out.append("\t\t\t}")
            out.append("\t\t}")
            out.append("\t\treturn Load%s(target, cfg), true" % cname)
        else:
            out.append("\t\treturn Load%s(target), true" % cname)
    out.append("\t}")
    out.append("\treturn nil, false")
    out.append("}")
    out.append("")
    return out


_TIME_IMPORT = '\t"time"\n'
_TIME_USE = re.compile(r"\btime\.")


def _drop_unused_time_import(module: str) -> str:
    """Remove the `"time"` import from a module that never uses it (issue
    #1559). A `lifecycle test` imports `time` for its waits (`time.Sleep`).
    Before issue #2505 one with no `unload` step emitted none; every lifecycle
    test now waits in its leftover dispose, so it always uses `time`, but other
    writers still may not, and go refuses to build a package with an unused
    import. Deciding on the finished text
    covers every writer of `time.` at once (a lifecycle wait, the teardown
    preamble's budgets, the timer preamble). The match is conservative: any
    `time.` token keeps the import, so the worst case is the old behavior."""
    head, sep, rest = module.partition(_TIME_IMPORT)
    if not sep or _TIME_USE.search(rest) or _TIME_USE.search(head):
        return module
    return head + rest


def _emit_v3_placement(ir: dict, package: str) -> str:
    """The placement runner's half of the combined renderer (see
    `_emit_v3_combined`): the same module, plus the interop bridge appended by
    `_emit_placement`."""
    return _emit_v3_combined(ir, package, placement=True)


def _emit_v3_combined(ir: dict, package: str, placement: bool = True) -> str:
    """A v3 typed-core composition in ONE package: the pure typed-core tier
    (record structs, ADT sealed interfaces, pure `fn`s, externs, plain `test`
    blocks, ordinary Go) PLUS the live stc-go components (service interfaces,
    keys, impls, load helpers). This is the go mirror of the rust tier's
    `_emit_v3`, which renders types and components in one module.

    Two callers reach it. `emit_placement` adds the interop bridge the
    placement runner links against. `emit` uses it for a document whose
    component the pure typed-core path would otherwise route past and DROP
    (issue #1321). The combined module is the third path that fork was
    missing, so the document is carried rather than refused.

    Record structs are emitted with EXPORTED, json-tagged fields (`_V3_TYPED_COMPONENTS`)
    so record values survive the bridge's plain-JSON wire encoding — the go
    mirror of the rust tier's serde derives, and the same convention the live
    stc-go path in `_emit` already uses for a document that declares types.
    The pure tier (`_emit_v3_go`) keeps unexported fields byte-for-byte with
    the frozen fixtures; no document that reaches the pure tier reaches here,
    so no frozen output moves."""
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    components = ir.get("components") or []
    ctx = _V3GoCtx(types, functions, externs)

    global _V3_MODE, _V3_TYPES, _V3_TYPED_COMPONENTS
    global _COMP_NEEDS_STDLIB, _COMP_NEEDS_MAP, _COMP_NEEDS_PARSE_INT
    global _COMP_NEEDS_STRCONV, _COMP_NEEDS_OVERFLOW32, _COMP_NEEDS_OVERFLOW
    global _COMP_NEEDS_ARITH32
    global _COMP_NEEDS_FLOAT_DIV, _COMP_NEEDS_FLOAT_REM, _COMP_NEEDS_EQ
    global _COMP_NEEDS_TIMER, _TIMER_COUNTER, _COMP_NEEDS_STREAM
    global _COMP_NEEDS_STREAM_DRAIN, _COMP_NEEDS_STREAM_EVENT
    global _STREAM_ITER_COUNTER
    global _COMP_NEEDS_TEARDOWN, _COMP_NEEDS_METHOD_WITNESSED
    global _WITNESSED_EXTERNS, _WITNESSED_COUNTER, _COMPENSATED_EXTERNS
    global _COMP_NEEDS_DECLARED
    global _FN_RET
    global _SECRET_MODE
    _SECRET_MODE = _declares_secret(ir)
    # item 320 / issue #1321: the declared return type of every top-level fn
    # and extern, which `_comp_infer` reads to type a call in a method body.
    # `_emit` has built this since item 320; this path never did, so every
    # method-body call answered `None` and a receiver-typed builtin guessed.
    _FN_RET = {}
    for _decl in list(functions) + list(externs):
        if _decl.get("name"):
            _FN_RET[_decl["name"]] = _decl.get("returns")
    _V3_MODE = True
    _V3_TYPES = types
    _V3_TYPED_COMPONENTS = True
    _COMP_NEEDS_STDLIB = False
    _COMP_NEEDS_MAP = False
    _COMP_NEEDS_PARSE_INT = False
    _COMP_NEEDS_STRCONV = False
    _COMP_NEEDS_OVERFLOW32 = False
    _COMP_NEEDS_ARITH32 = False
    _COMP_NEEDS_OVERFLOW = False
    _COMP_NEEDS_FLOAT_DIV = False
    _COMP_NEEDS_FLOAT_REM = False
    _COMP_NEEDS_EQ = False
    _COMP_NEEDS_TIMER = False
    _TIMER_COUNTER = 0
    _STREAM_ITER_COUNTER = 0
    _COMP_NEEDS_STREAM = False
    _COMP_NEEDS_STREAM_DRAIN = False
    _COMP_NEEDS_STREAM_EVENT = False
    _COMP_NEEDS_TEARDOWN = False
    _COMP_NEEDS_METHOD_WITNESSED = False
    _COMP_NEEDS_DECLARED = False
    global _COMP_NEEDS_JOURNAL
    _COMP_NEEDS_JOURNAL = False
    # issue #2009: this path emits the host runtime too, so it must decide
    # for itself whether the document can read the write journal.
    global _JOURNAL_MODE
    _JOURNAL_MODE = _journal_readable(ir)
    # items 243/247: the document's witnessed externs by name. `_emit` has
    # built this registry since item 243; this path never did, so
    # `_witnessed_extern` matched nothing and a witnessed effect in a carried
    # component lowered as an ORDINARY bracket with a nil inverse: the proof
    # inverse silently dropped, no teardown frame, no compensation phase. The
    # emitted module compiled, which is why nothing caught it.
    _WITNESSED_EXTERNS = {
        ext["name"]: ext for ext in externs
        if ext.get("class") == "witnessed"
    }
    _COMPENSATED_EXTERNS = _compensated_table(externs)
    _set_ui_facts(ir)
    _WITNESSED_COUNTER = 0

    has_lifecycle = any(t.get("lifecycle") for t in tests)
    # item 102: a lifecycle test's `advance` step drives the clock coeffect,
    # which lives in the timer preamble. A component with a timer normally
    # flags it, but an `advance` alone is enough (`_emit` does the same scan).
    if any(
        s.get("step") == "advance"
        for t in tests if t.get("lifecycle")
        for s in (t.get("body") or [])
    ):
        _COMP_NEEDS_TIMER = True
    has_spawn = _spawn_targets(ir) and any(
        comp.get("body") or comp.get("provides") for comp in components)

    # render every body first so the feature flags settle before assembly
    body: list[str] = []
    if types:
        body.extend(_emit_v3_go_types(types))
    if externs:
        body.extend(_emit_v3_go_externs(externs, ctx, journal=_RECORD_MODE))
    pure_tests = [t for t in tests if not t.get("lifecycle")]
    global _GO_CODEC_ACTIVE
    _GO_CODEC_ACTIVE = True
    try:
        if functions:
            body.extend(_emit_v3_go_functions(functions, ctx))
        if pure_tests:
            body.extend(_emit_v3_go_tests(pure_tests, ctx))
    finally:
        _GO_CODEC_ACTIVE = False
    # issue #3611: the functions `decode`/`encode` call; nothing when unused
    codec = _go_codec_section(ir, types)
    body.extend(codec)
    if has_lifecycle:
        # a lifecycle test is a script over the live composition (FR-5): it
        # drives the stc-go LoadX helpers below, so it is emitted after them
        # and must reference them (it appends to `body` in place).
        _emit_stc_lifecycle_tests(ir, body)

    # ---- live stc-go components -----------------------------------------
    body.append("")
    body.append("// ---- live stc-go components (placement) -------------------")
    body.extend(_emit_services(ir.get("services", {})))
    _emit_keys(ir, body)
    _emit_realm_helper(ir, body)
    for comp in components:
        _emit_component(comp, ir.get("services", {}), body)
    _emit_load_helpers(ir, body)
    _emit_spawn_support(ir, body)
    host_stubs = _emit_host_stubs(ir)

    # feature flags, mirroring _emit_v3_go's blob scan for the pure tier
    blob = json.dumps({
        "types": types, "functions": functions,
        "externs": externs, "tests": tests,
    })
    used_opt = ("Opt[" in blob) or ('"optfield"' in blob) or ('"optcall"' in blob)
    if ctx.needs_parse_int:
        used_opt = True
    used_map = ('"maplit"' in blob) or any(
        f'"method": "{m}"' in blob for m in ("set", "lookup", "has",
                                             "size", "keys", "remove"))
    if used_map:
        used_opt = True
    used_result = ("Result[" in blob) or any(
        f'"method": "{m}"' in blob for m in _GO_CHECKED_FORMS)
    # the Map SUBSCRIPT helper (issue #957), gated on its own like above
    body_blob = "\n".join(body)
    used_map_index = "revlMapIndex(" in body_blob

    # The two tiers in this one package disagree about what a Result IS. The
    # pure typed-core renderer builds the FLAT STRUCT form (item 434 (d):
    # `.Ok` / `.OkV` / `.ErrV`, `_V3_RESULT_PREAMBLE`); the component renderer
    # and a witnessed `@go` extern body build the SEALED INTERFACE form
    # (`RevlOk[T, E]` / `RevlErr[T, E]`, `_COMP_RESULT_PREAMBLE`). Only one of
    # the two can be declared in a package. `_emit` declares the sealed form
    # and `_emit_v3_go` the struct form, each on a path that renders one tier;
    # this path renders BOTH, and picked the struct form unconditionally, so a
    # witnessed extern's hand-written `RevlOk[...]` did not resolve.
    #
    # Decide from what the RENDERED body actually built (the discipline
    # `_emit` already uses for its own Result scan) rather than from the IR:
    # a declared `Result[T, E]` return type alone builds neither form.
    sealed_result = ("RevlOk[" in body_blob) or ("RevlErr[" in body_blob)
    struct_result = ("OkV" in body_blob) or ("ErrV" in body_blob)
    if sealed_result and struct_result:
        raise EmitError(
            "this document needs BOTH Result representations in one Go "
            "package: the component tier builds the sealed-interface form "
            "(RevlOk/RevlErr, from a witnessed extern or a witnessed effect "
            "step) and the pure typed-core tier builds the flat-struct form "
            "(Ok/OkV/ErrV, from a `match` on a Result or a checked division). "
            "Go declares one `RevlResult[T, E]` per package, so the two "
            "cannot share this module. Split the witnessed extern and the "
            "Result-matching pure fn into separate documents"
        )

    imports: list[str] = []
    if pure_tests or has_lifecycle:
        imports.append('\t"testing"')
    if ctx.needs_fmt:
        imports.append('\t"fmt"')
    if has_lifecycle:
        imports.append('\t"reflect"')
        imports.append('\t"time"')
        imports.append('\tstdctx "context"')
    if (ctx.needs_reflect or _COMP_NEEDS_EQ) and not has_lifecycle:
        imports.append('\t"reflect"')
    if _SECRET_MODE and not has_lifecycle and not ctx.needs_reflect:
        # item 421 F6(e): revlRememberSecret walks a declared value with
        # reflect, so a container's leaves register beside its own faces (Go
        # rejects a repeated import, hence the guard).
        imports.append('\t"reflect"')
    if ctx.used_stdlib or _COMP_NEEDS_STDLIB:
        imports.append('\t"strings"')
        imports.append('\t"unicode/utf8"')
    if _SECRET_MODE:
        # item 421 F6: the confidentiality funnel's exact-match replace.
        imports.append('\t"strings"')
        # item 421 F6(d): the registry derives the escaped face a sink renders a
        # value with from `json.Marshal` itself, so the encoder has to be in
        # scope whenever a marking is declared.
        imports.append('\t"encoding/json"')
    if ctx.needs_ftoa:
        imports.append('\t"math"')
        imports.append('\t"strconv"')
        imports.append('\t"strings"')
    if ctx.needs_float_rem or _COMP_NEEDS_FLOAT_REM:
        imports.append('\t"math"')
    if "revldebug." in body_blob:
        # issue #2481: a recovered panic carries the go stack
        imports.append(_GO_DEBUG_IMPORT)
    if ctx.needs_strconv or _COMP_NEEDS_STRCONV:
        imports.append('\t"strconv"')
    if _COMP_NEEDS_TEARDOWN:
        # `runCompensationPhase`'s budget/deadline (`time`) and the two
        # `REVL_COMPENSATION_*_MS` env reads (`os`, `strconv`). The live path
        # in `_emit` guards each against Go's single-import rule by hand; this
        # block is de-duplicated by the `sorted(set(imports))` below.
        imports.append('\t"time"')
        imports.append('\t"os"')
        imports.append('\t"strconv"')
    if (_RECORD_MODE and _COMP_NEEDS_TEARDOWN) or _COMP_NEEDS_STREAM_EVENT:
        # item 322 Slice 1 (the durable WAL sink) and item 130 Slice 5 (a typed
        # event decodes the delivered item against its derived schema) both
        # marshal with encoding/json, the way `_emit` imports it for the same
        # two producers.
        imports.append('\t"encoding/json"')
    if ctx.needs_strings:
        imports.append('\t"strings"')
    # The host runtime's Map.Keys and _V3_MAP_PREAMBLE's revlMapKeys both sort
    # with slices.Sort (item 434 (h)); the host runtime is unconditional on
    # this tier, so the import is too.
    imports.append('\t"slices"')
    if has_spawn:
        imports.append('\tstdctx "context"')
    imports.extend(_go_codec_imports(codec))
    # packages a @go extern body hoisted via `//revl:import` (issue #2457);
    # the `sorted(set(imports))` below drops one this block already imports
    _go_refuse_extern_alias_clash(
        imports + ['\t"fmt"', '\t"sync"', '\tstc "github.com/0xdenny218/stc-go"'],
        ctx)
    for import_spec in sorted(ctx.extern_imports):
        imports.append(f"\t{import_spec}")
    # the stc-go side always needs fmt + sync + the runtime
    imports.append('\t"fmt"')
    imports.append('\t"sync"')
    imports.append('\tstc "github.com/0xdenny218/stc-go"')

    out: list[str] = []
    out.append("// Code generated by backends/go/emit.py — DO NOT EDIT.")
    out.append("// revl -> cordis-go (ir_version 3, typed-core + live components):")
    if placement:
        out.append("// the pure typed-core tier (records/ADTs/pure fns) plus the stc-go")
        out.append("// components and the interop bridge, in one package (placement).")
    else:
        out.append("// the pure typed-core tier (records/ADTs/pure fns) plus the stc-go")
        out.append("// components, in one package.")
    out.append("package %s" % package)
    out.append("")
    if imports:
        out.append("import (")
        out.extend(sorted(set(imports)))
        out.append(")")
        out.append("")
    out.append("var _ = fmt.Sprintf")
    out.append("")
    out.append(_host_runtime())
    if (ctx.needs_reflect or _COMP_NEEDS_EQ) and not has_lifecycle:
        # structural equality (record/ADT `==` through DeepEqual)
        out.append("func revlEq(a, b any) bool { return reflect.DeepEqual(a, b) }")
        out.append("")
        out.append(_V3_LIST_INDEX_OF_EQ)
        out.append("")
    if ctx.needs_any_index:
        out.append(_V3_ANY_INDEX_HELPER)
    if ctx.needs_float_div or _COMP_NEEDS_FLOAT_DIV:
        out.append(_REVL_DIV_HELPER)
        out.append("")
    if ctx.needs_float_lit:
        out.append("func revlF(v float64) float64 { return v }")
        out.append("")
    if ctx.needs_ftoa:
        out.append(_V3_FTOA_HELPER)
        out.append("")
    # `or _COMP_NEEDS_OVERFLOW`: the trapping Int ops can come from a
    # component METHOD body as well as from a top-level fn (issue #2198), and
    # the method renderer does not write into `ctx`.
    if ctx.needs_overflow or _COMP_NEEDS_OVERFLOW:
        out.append(_V3_OVERFLOW_HELPER)
        out.append("")
    # `or _COMP_NEEDS_OVERFLOW32`: the narrow can come from a component
    # METHOD body as well as from a top-level fn (issue #1347), and the
    # method renderer does not write into `ctx`.
    if ctx.needs_overflow32 or _COMP_NEEDS_OVERFLOW32:
        out.append("func revlAddI32(a, b int32) int32 { return revlToI32("
                   "int64(a) + int64(b)) }")
        out.append("func revlSubI32(a, b int32) int32 { return revlToI32("
                   "int64(a) - int64(b)) }")
        out.append("func revlMulI32(a, b int32) int32 { return revlToI32("
                   "int64(a) * int64(b)) }")
        out.append("func revlToI32(v int64) int32 {")
        out.append("\tif v < -2147483648 || v > 2147483647 {")
        out.append('\t\tpanic("revl: Int32 overflow")')
        out.append("\t}")
        out.append("\treturn int32(v)")
        out.append("}")
        out.append("")
    if ctx.needs_int_arith:
        out.append("func revlDivTrunc(a, b int64) int64 {")
        out.append("\tif a == (-9223372036854775807 - 1) && b == -1 {")
        out.append('\t\tpanic("revl: Int overflow")')
        out.append("\t}")
        out.append("\treturn a / b")
        out.append("}")
        out.append("")
        out.append("func revlDivFloor(a, b int64) int64 {")
        out.append("\tif a == (-9223372036854775807 - 1) && b == -1 {")
        out.append('\t\tpanic("revl: Int overflow")')
        out.append("\t}")
        out.append("\tq := a / b")
        out.append("\tif a%b != 0 && ((a < 0) != (b < 0)) {")
        out.append("\t\tq--")
        out.append("\t}")
        out.append("\treturn q")
        out.append("}")
        out.append("")
        # Euclidean division without negating either operand. The old body
        # was `b > 0 ? divFloor(a, b) : -divFloor(a, -b)`, and BOTH negations
        # are partial in two's complement: `-b` wraps for b == Int.MIN (so
        # `a.div_euclid(Int.MIN)` answered the negation of the right quotient)
        # and the leading `-` wraps for b == -1 (so `Int.MIN.div_euclid(-1)`
        # answered Int.MIN where the true quotient 2^63 must trap). This is
        # the shape rust's std uses: truncate, then step the quotient toward
        # the divisor's sign when the truncated remainder is negative.
        out.append("func revlDivEuclid(a, b int64) int64 {")
        out.append("\tq := revlDivTrunc(a, b)")
        out.append("\tif a%b < 0 {")
        out.append("\t\tif b > 0 {")
        out.append("\t\t\tq--")
        out.append("\t\t} else {")
        out.append("\t\t\tq++")
        out.append("\t\t}")
        out.append("\t}")
        out.append("\treturn q")
        out.append("}")
        out.append("")
        out.append("func revlMod(a, b int64) int64 {")
        out.append("\tm := b")
        out.append("\tif m < 0 {")
        out.append("\t\tm = -m")
        out.append("\t}")
        out.append("\tr := a % m")
        out.append("\tif r < 0 {")
        out.append("\t\tr += m")
        out.append("\t}")
        out.append("\treturn r")
        out.append("}")
        out.append("")
    if used_opt:
        out.append(_V3_OPT_PREAMBLE)
    if ctx.needs_parse_int or _COMP_NEEDS_PARSE_INT:
        # after the Opt preamble: revlParseInt's return type is RevlOpt
        out.append(_V3_PARSE_INT_HELPER)
    if sealed_result:
        # the component tier's form (see the fork above): a witnessed extern's
        # `@go` body hand-constructs RevlOk/RevlErr, and `_emit_witnessed_step`
        # asserts on them.
        out.append(_COMP_RESULT_PREAMBLE)
    elif used_result or "RevlResult[" in body_blob:
        # issue #1892: a component signature that takes a Result renders the
        # type (`_go_type`) without the IR's `types`/`functions` spelling one,
        # so the rendered body decides here too. Nothing in that body
        # constructs a sealed `RevlOk`/`RevlErr`, so the struct form is the
        # one that agrees with the pure tier beside it.
        out.append(_V3_RESULT_PREAMBLE)
    if used_map or _COMP_NEEDS_MAP:
        out.append(_V3_MAP_PREAMBLE)
    if used_map_index:
        out.append(_V3_MAP_INDEX_HELPER)
    if ctx.used_stdlib or _COMP_NEEDS_STDLIB:
        out.append(_V3_STDLIB_PREAMBLE)
    if _COMP_NEEDS_TEARDOWN:
        out.append(_teardown_preamble(_COMP_NEEDS_METHOD_WITNESSED))
        if _COMP_NEEDS_DECLARED:
            out.append(_REVL_DECLARED)
        if _COMP_NEEDS_UI:
            out.append(_REVL_UI_TRANSACTION)
        if _RECORD_MODE:
            # item 322 Slice 1: the durable WAL sink the teardown records
            # through. `_emit` appends it beside the teardown preamble; a
            # carried document emitted with `--record` got the teardown and
            # not the sink.
            out.append(_RECORD_PREAMBLE)
    if _COMP_NEEDS_TIMER:
        out.append(_TIMER_PREAMBLE)
    if _COMP_NEEDS_STREAM:
        out.append(_STREAM_PREAMBLE)
    if _COMP_NEEDS_STREAM_DRAIN:
        out.append(_STREAM_DRAIN_PREAMBLE)
    if _COMP_NEEDS_STREAM_EVENT:
        out.append(_STREAM_EVENT_PREAMBLE)
    out.extend(body)
    out.extend(host_stubs)

    return _drop_unused_time_import("\n".join(out).rstrip() + "\n")


def emit_placement(ir: dict, package: str = "emitted") -> str:
    """The Go source for a placement runner's `emitted` package: the ordinary
    module (proxied/served interfaces, impls, load helpers) followed by the
    interop-bridge file (proxy/stub/dispatch + runner entry points). Emitted
    as two logical files concatenated with a form-feed sentinel the build step
    splits on, so each carries its own import block.

    A v3 typed-core composition (components + top-level pure declarations)
    takes the combined path: the typed-core tier and the live stc-go
    components in one module, plus the bridge — records and ADTs cross the
    seam (records as json-tagged structs, variants as {"$kind","$value"})."""
    # Restore the per-emit component-tier globals on the way out; the typed
    # `_emit_v3_placement` path sets them and would otherwise leak
    # (see `_reset_v3_typed_component_state`).
    try:
        return _emit_placement(ir, package)
    finally:
        _reset_v3_typed_component_state()


def _emit_placement(ir: dict, package: str = "emitted") -> str:
    # `--record` is an `emit` option; placement never sets it. Pin it here so
    # the flag cannot arrive holding whatever the previous `emit(record=True)`
    # left behind (`_reset_v3_typed_component_state` restores three globals,
    # not this one).
    global _RECORD_MODE
    _RECORD_MODE = False
    ir = _dedup_colour_erased_poly_externs(ir)  # item 388, stage 6
    # Before any branching, so every branch gets the same answer about whether
    # the document is admissible at all (issue #1379). Two of the three
    # branches below reach `emit`, which runs this again; it only reads the
    # document, so a second run costs a walk and cannot change the verdict.
    _refuse_inadmissible_document(ir)
    has_top_level = bool(ir.get("functions") or ir.get("types")
                         or ir.get("externs") or ir.get("tests"))
    if ir.get("ir_version") == 3:
        if not ir.get("components"):
            raise EmitError(
                "placement on the go backend needs at least one live "
                "component to boot; this v3 document is pure typed-core "
                "(no components)")
        if has_top_level:
            module = _emit_v3_placement(ir, package)
        else:
            module = emit(ir, package)
    else:
        module = emit(ir, package)
    bridge_lines = _emit_go_bridge(ir)
    if not bridge_lines:
        raise EmitError("placement needs at least one `service` to bridge")
    bridge_lines.extend(_emit_v3_bridge_helpers(ir.get("types") or {}))
    if _SECRET_MODE:
        # item 421 F5 — stage 2 of the seam funnel. The registry that knows the
        # composition's `Secret[T]` values (`revlRedactText`, `revlMarkSecret`)
        # lives in THIS generated package (its provide methods call
        # revlMarkSecret, its extern wrappers call revlSecretResult), but the
        # funnel that has to consult it is SeamFailure in the separate `bridge`
        # package. The generated package already imports `bridge` (the header
        # below), so installing the hook from this side is a plain assignment;
        # the reverse -- bridge/dialing into a package-private revlRedactText --
        # is what Go's lack of cross-package reflection, and the import cycle an
        # `emitted` import from `bridge` would create, both put out of reach.
        # Emitted only in secret mode: a marking-free placement sets no hook, so
        # every funnel stays the identity it was.
        bridge_lines.extend([
            "// revlInstallSecretScrub wires stage 2 into the seam funnels.",
            "func init() { bridge.SecretScrub = revlRedactText }",
        ])
    header = [
        "// Code generated by backends/go/emit.py (placement bridge) — DO NOT EDIT.",
        "// revl interop bridge over a Unix socket; wire-compatible with",
        "// backends/python/bridge.py (docs/interop-bridge.md §3).",
        "package %s" % package,
        "",
        "import (",
        '\t"encoding/json"',
        '\t"fmt"',
        "",
        '\tstc "github.com/0xdenny218/stc-go"',
        "",
        '\t"revl.goplacement/bridge"',
        ")",
        "",
        "var _ = json.Marshal",
        "var _ = fmt.Sprintf",
        "",
    ]
    bridge_src = "\n".join(header + bridge_lines) + "\n"
    # \f (form feed) sentinel separates gen.go from bridge_gen.go for the build.
    return module + "\f" + bridge_src


def main(argv):
    # `--record` (item 322 Slice 1) wires the witnessed teardown to a durable
    # WAL sink for crash recovery; off by default so ordinary emission is
    # byte-identical.
    args = [a for a in argv[1:] if a != "--record"]
    record = "--record" in argv[1:]
    if not args:
        print("usage: emit.py <ir.json> [package] [--record]", file=sys.stderr)
        return 2
    package = args[1] if len(args) > 1 else "emitted"
    with open(args[0], encoding="utf-8") as f:
        ir = json.load(f)
    sys.stdout.write(emit(ir, package, record=record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))

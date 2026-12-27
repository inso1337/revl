"""revl backend emitter — cordis v4 (TypeScript) target.

Pure-Python (stdlib only), per docs/backend-ir.md: `emit(ir: dict) -> str`
produces one idiomatic TypeScript module from an IR document.

Lowering summary (see REPORT.md for the reasoning):

- The whole component body is lowered into a SINGLE `ctx.effect(function* ...)`
  generator.  This is deliberate: cordis disposes *top-level* fiber effects
  concurrently (`Fiber._unload` uses `Promise.all`), but disposers collected by
  one `fiber.effect(generator)` are run strictly sequentially in LIFO order.
  One generator per body is what makes R1 (LIFO) and R3 (dependents fully
  deactivate before the provider's earlier effects are reverted) hold.
- `let-effect` / `effect` steps -> plain evaluation + `yield $revl_frame.bracket(...)`.
  A witnessed acquisition (item 243) instead registers through
  `$revl_frame.transactional(...)`, Ok-conditional. Both, plus a compensation
  (`emit ... compensate ...` -> `$revl_frame.compensation(...)`, item 247),
  join the SAME LIFO stack via one `Frame` per activation (item 243 Slice 2b,
  docs/design/teardown-contract.md) — see runtime.ts's Frame section for the
  two-phase abort mechanism (the `begin`/`drain` sentinel yields).
- `provide` steps -> `yield ctx.provide(name, impl)`.  The withdrawal inverse
  is the runtime's own (R5); yielding the wrapper reparents it into the body
  effect at the correct LIFO position.
- `emit` steps -> plain calls; a `compensate` clause additionally registers a
  compensation entry (see above). So does an emitted extern that DECLARES its
  own `compensate` (item 254), at every site: the activation body, a
  provide-method body and a timer firing (issue #1592).
- `req` expressions -> `ctx.<name>` (the fiber's committed view; stays
  readable during teardown).
- `effect` steps inside provide-method bodies -> `ctx.effect(() => ...)`,
  which joins the component fiber's accumulator (coeffect operations are
  effects). NOT routed through `Frame` (item 243's witnessed/transactional
  entry kind is activation-body-only, matching the frontend's own refusal of
  a witnessed call outside effect position; ordinary method-body
  brackets/compensations are unchanged by this slice).
- `format` expressions -> template literals.

CLI: `python3 emit.py <ir.json> [> out.ts]`.
"""

from __future__ import annotations

import json
import math
import re
import sys
import textwrap
from contextvars import ContextVar
from typing import Any, Optional

__all__ = ["emit", "EmitError"]

IDENT_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*$")

# A comment has no escape syntax, so author text that reaches one is made
# safe by breaking the sequences that END a comment: a line terminator (`//`)
# and `*/` (`/* */`). See `_comment_text`.
_COMMENT_LINE_BREAK_RE = re.compile(r"[\r\n\u0085\u2028\u2029]")

# Names the emitted scaffolding uses as a BARE IDENTIFIER, so a user *binding*
# or *parameter* may not shadow them. `_ident` enforces this at the roles whose
# spelling is internal (renaming instead of refusing, A3/issue #2132) and
# `_raw_field` does not, because a record field / service method name is a
# property KEY, a namespace the scaffolding never occupies — except a
# `config field`, whose key is written by two helpers and so stays refused
# (see `_raw_field`).
EMITTER_RESERVED = {"ctx", "config", "rawConfig", "host", "Context"}

# JS/TS reserved words (enough to reject anything the IR should never contain).
JS_RESERVED = {
    "await", "break", "case", "catch", "class", "const", "continue",
    "debugger", "default", "delete", "do", "else", "enum", "export",
    "extends", "false", "finally", "for", "function", "if", "import", "in",
    "instanceof", "let", "new", "null", "return", "static", "super",
    "switch", "this", "throw", "true", "try", "typeof", "var", "void",
    "while", "with", "yield",
}

# The standard global object's VALUE properties (issue #1910). These are legal
# identifiers, not keywords, so they are a separate family from `JS_RESERVED`:
# a keyword is illegal as a name, a global is legal and merely SHADOWING. The
# distinction matters because the two families collide at different positions.
#
# A user ADT case is emitted as a module-scope `export function <Case>()`, so a
# case named `Date` put a `Date` binding in the module's scope and every `@ts`
# extern body in that module lost the host's own `Date` — `new Date(ms)` then
# resolves to the case constructor and the emitted module stops type-checking.
# The escape is applied ONLY where a case name becomes a module-scope binding
# (`_emit_ts_types`); the case name stays verbatim everywhere it is a *tag*
# string or a `case` label, where it shadows nothing.
JS_GLOBAL_RESERVED = frozenset({
    "AggregateError", "Array", "ArrayBuffer", "BigInt", "BigInt64Array",
    "BigUint64Array", "Boolean", "DataView", "Date", "Error", "EvalError",
    "FinalizationRegistry", "Float32Array", "Float64Array", "Function",
    "Infinity", "Int8Array", "Int16Array", "Int32Array", "Intl", "JSON", "Map",
    "Math", "NaN", "Number", "Object", "Promise", "Proxy", "RangeError",
    "ReferenceError", "Reflect", "RegExp", "Set", "SharedArrayBuffer", "String",
    "Symbol", "SyntaxError", "TypeError", "URIError", "Uint8Array",
    "Uint8ClampedArray", "Uint16Array", "Uint32Array", "WeakMap", "WeakRef",
    "WeakSet", "decodeURI", "decodeURIComponent", "encodeURI",
    "encodeURIComponent", "escape", "eval", "globalThis", "isFinite", "isNaN",
    "parseFloat", "parseInt", "undefined", "unescape", "arguments",
    # environment globals the emitted module runs beside (node/web, the two
    # hosts `@ts` bodies are written against)
    "AbortController", "AbortSignal", "Blob", "Buffer", "TextDecoder",
    "TextEncoder", "URL", "URLSearchParams", "atob", "btoa", "clearInterval",
    "clearTimeout", "console", "crypto", "fetch", "performance", "process",
    "queueMicrotask", "setInterval", "setTimeout", "structuredClone",
})

# `Int` is 64-bit two's complement (docs/arithmetic.md) and a JS `number` is an
# IEEE double, exact only to 2^53 — it cannot represent `9223372036854775807`
# at all. `Int` is therefore `bigint`, which is arbitrary precision, so this
# tier *imposes* the 64-bit bound (`revlI64`) exactly as python does.
# `Float` is IEEE 754 binary64 and stays `number`: a different type, and the
# two never mix in JS (`1n + 1` throws), so every operation is rendered
# consistently typed from the IR's `operands` annotation.
# `Int32` is a JS `number`: a double holds every i32 exactly (2^53 >> 2^31),
# so the arithmetic is cheap and only the bound needs imposing. It is a
# *distinct* representation from `Int` (bigint) on purpose — bigint and number
# do not mix in JS, which is exactly the width-mixing the checker also forbids
# (docs/arithmetic.md).
TYPE_MAP = {"Str": "string", "Int": "bigint", "Int32": "number",
            "Bool": "boolean", "Float": "number", "Bytes": "Uint8Array"}

# Members cordis's Context already owns; a provision key colliding with one
# would shadow framework API (or be refused by the runtime). The host knows
# its own surface, so this rejection lives in the backend, not the frontend.
CONTEXT_MEMBERS = {
    "root", "fiber", "registry", "reflect", "events", "logger", "runtime",
    "effect", "extend", "isolate", "intercept", "inject", "plugin",
    "on", "once", "emit", "parallel", "serial", "bail", "waterfall",
    "get", "set", "provide", "accessor", "mixin", "baseUrl",
}

# A service key becomes a PROPERTY on cordis's Context (`ctx.<key>`, both where
# a provider installs it and where a consumer reads it, `_expr`'s
# `ctx.{requirement}` at the require site). That property lookup walks the JS
# prototype chain and hits cordis's own accessor Proxy, so a key that collides
# with an inherited member never reaches the injected service — the #553
# cluster-C consumer-side hijack, silent on this tier where py/go resolve the
# same key from a string-keyed store:
#   * `then` makes the host object THENABLE — awaiting a fiber/context that
#     carries it re-invokes `.then`, and cordis returns `undefined` for it on
#     purpose to stay un-thenable, so `ctx.then` is never the service;
#   * `constructor` / `prototype` / `toString` / `valueOf` / `hasOwnProperty` /
#     `__proto__` / … are `Object.prototype` (and `Function.prototype`) members
#     every object already answers, so `ctx.<key>` returns the inherited value,
#     not the service (and cannot be a clean own-property either);
#   * a `_`-prefixed key is cordis's reserved internal namespace (its Proxy
#     does not surface it as a service).
# None can be safely renamed the way a `_mangle` handles a JS *keyword*: a key
# is the wire string a provider and a consumer match on (see `_ident`'s "a
# property key is therefore NEVER `_mangle`d"), and appending `_` would not even
# lift a `_`-prefixed name out of the reserved namespace. So, like the existing
# `CONTEXT_MEMBERS` rejection, an unsafe key is refused at emit with a clean
# message telling the author to rename it — a loud portability error in place of
# a silent wrong resolution. `_is_reserved_service_key` / `_reject_service_key`
# fold all three cases together and are applied to BOTH provide and require
# keys (the require side was previously unguarded).
_JS_MEMBER_KEYS = frozenset({
    "then", "catch", "finally",
    "constructor", "prototype", "__proto__",
    "toString", "toLocaleString", "valueOf",
    "hasOwnProperty", "isPrototypeOf", "propertyIsEnumerable",
    "__defineGetter__", "__defineSetter__",
    "__lookupGetter__", "__lookupSetter__",
    "length", "name", "apply", "call", "bind", "caller", "arguments",
})


def _is_reserved_service_key(key: object) -> bool:
    """Whether `key`, used as a `ctx.<key>` service property, would collide with
    a cordis Context member, an inherited JS prototype member, or cordis's
    reserved `_`-prefixed internal namespace (see `_JS_MEMBER_KEYS`)."""
    return (isinstance(key, str)
            and (key in CONTEXT_MEMBERS
                 or key in _JS_MEMBER_KEYS
                 or key.startswith("_")))


def _reject_service_key(key: object, role: str, component: object) -> None:
    """Refuse a provide/require key that cannot be a safe `ctx.<key>` property."""
    if not _is_reserved_service_key(key):
        return
    if isinstance(key, str) and key.startswith("_"):
        why = ("cordis reserves the `_`-prefixed namespace for its own "
               "internals, so it is never surfaced as a service")
    elif isinstance(key, str) and key in CONTEXT_MEMBERS:
        why = f"`ctx.{key}` is already a cordis Context member"
    elif key == "then":
        why = ("`then` makes the host object thenable, so cordis returns "
               "undefined for it rather than the injected service")
    else:
        why = (f"`ctx.{key}` is an inherited JavaScript object member, so it "
               f"shadows the injected service")
    raise EmitError(
        f"{role} key {key!r} in component {component!r} is not host-safe on "
        f"the ts tier: {why}. Rename the key."
    )


def _split_ts_types(inner: str) -> list[str]:
    """Split a type argument list on commas outside `[...]`, `(...)` and `{...}`.

    The brace clause keeps a structural record parameter type whole (issue #2297)."""
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(inner):
        if ch in "[({":
            depth += 1
        elif ch in "])}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(inner[start:i].strip())
            start = i + 1
    parts.append(inner[start:].strip())
    return parts


def _split_fn_type(name: str) -> "tuple[list[str], str] | None":
    """`"(Int, Str) -> Bool"` -> `(["Int", "Str"], "Bool")`, else None.

    A function type (docs/function-types.md) is the one surface type not
    spelled `Head[Args]`, so it is recognised before the generic path.
    """
    if not name.startswith("("):
        return None
    depth = 0
    for i, ch in enumerate(name):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth == 0:
                rest = name[i + 1:].lstrip()
                if not rest.startswith("->"):
                    return None
                inner = name[1:i].strip()
                return (_split_ts_types(inner) if inner else []), rest[2:].strip()
    return None


def _is_async_fn_type(type_name: object) -> bool:
    """True for a function type whose declared return is `Async[…]` — the
    item-92 spelling that colors a first-class callback parameter."""
    if not isinstance(type_name, str):
        return False
    fn = _split_fn_type(type_name.strip())
    if fn is None:
        return False
    _, returns = fn
    return returns.strip().startswith("Async[")


def _ts_type(name: object, known_types: "frozenset[str]" = frozenset()) -> str:
    """Surface type -> TS type (IR v1/A6).

    `known_types` is the set of type names this document actually *declares*
    (and therefore emits an `interface`/`type` alias for — see `_emit_ts_types`).
    A bare name is rendered by that declared name only when it is in the set;
    any other unrecognised name is opaque and maps to `unknown`.

    This distinction is the whole point of the pass (harness findings #19 vs the
    item-89 regression). A record-typed service parameter in an IR v3 document —
    where the record IS declared — must render by name (`List[Msg]` -> `Msg[]`)
    so the emitted service interface lines up with the emitted `interface Msg`.
    But an IR v1/v2 document has no `type` declarations at all: a name like
    `examples/user_cache.rvl`'s `Row` (`List[Row]`) resolves to nothing, so it
    is opaque and erases to `unknown` — exactly as the java tier erases the same
    `Row` to `Object` and rust to `Value`. Rendering it by name emitted a
    dangling `Row[]` that `tsc` rejects with `Cannot find name 'Row'`.
    """
    if not isinstance(name, str) or not name:
        return "unknown"
    if name in TYPE_MAP:
        return TYPE_MAP[name]
    fn = _split_fn_type(name.strip())
    if fn is not None:
        # revl `(Int, Str) -> Bool` is TS `(a0: number, a1: string) => boolean`.
        # TS function types *require* parameter names and revl's do not carry
        # them, so positional placeholders are supplied here; they are not
        # observable at any call site.
        params, returns = fn
        rendered = ", ".join(
            f"a{i}: {_ts_type(p, known_types)}" for i, p in enumerate(params))
        return f"(({rendered}) => {_ts_type(returns, known_types)})"
    generic = re.match(r"^(\w+)\[(.+)\]$", name)
    if generic:
        head, inner = generic.group(1), generic.group(2)
        if head == "List":
            # A union element (`Opt`, `Result`) is parenthesised: `[]` binds
            # tighter than `|` (issue #2297, the v3 path's `_ts_v3_list_type`).
            return _ts_v3_list_type(_ts_type(inner, known_types))
        if head == "Task":
            return f"RevlTask<{_ts_type(inner, known_types)}>"
        if head == "Opt":
            return f"{_ts_type(inner, known_types)} | undefined"
        if head == "Map":
            return (f"Map<{_ts_type(inner.split(',')[0].strip(), known_types)}, "
                    f"{_ts_type(inner.split(',')[1].strip(), known_types)}>")
        if head == "Result":
            return (f'{{ kind: "Ok"; value: {_ts_type(inner.split(",")[0].strip(), known_types)} }}'
                    f' | {{ kind: "Err"; value: {_ts_type(inner.split(",")[1].strip(), known_types)} }}')
    # A declared v3 record/ADT name (Msg, ToolReq, ...) is emitted as an
    # interface/type alias above; route it through the v3 renderer so a service
    # signature carrying that record renders it by name (harness finding #19).
    # An *undeclared* name has nothing to render against and stays opaque.
    if name in known_types:
        return _ts_v3_type(name)
    return "unknown"


class EmitError(ValueError):
    """The IR document violates the backend contract."""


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


# Dispatcher conformance (roadmap item 76a). This tier converged to ONE
# expression renderer (`_expr`) covering both IR dialects, so the table below
# has a single entry: every kind the frontend can produce in either position
# must render through it, or be deliberately refused with a named
# tier-limit EmitError — never the "unsupported expression kind"
# fall-through. tests/test_expr_dispatcher_conformance.py checks this table
# against src/revl/lower.py's EXPR_KINDS and against the renderer's source.
# `hole` is refused at the document level by the pre-emit walk.
EXPR_DISPATCHERS: dict[str, frozenset[str]] = {
    "renderer": frozenset({
        "adt", "arrow", "bin", "builtin", "call", "config", "field", "fn",
        "format", "host", "if", "index", "instance-get", "interp", "len",
        "list", "lit", "maplit", "match", "name", "optcall", "optfield",
        "record", "record_update", "req", "spawn", "un", "var",
    }),
}
EXPR_REFUSED: frozenset[str] = frozenset({"hole"})


KEY_NAMESPACE_SEP = "::"


def _key_binding(key: str) -> str:
    """The trailing segment of a (possibly namespaced) provision key — the
    `req` IR names a requirement by its BINDING, never by the qualified key
    (src/revl/lower.py::_key_binding)."""
    return key.rsplit(KEY_NAMESPACE_SEP, 1)[-1]


def _host_key(key: str) -> str:
    """The host identifier/registry spelling of a provision key (issue #1914).

    A namespaced key (`acme::greeter`, docs/namespacing.md) is the compiler's
    WIRING identity: G2 conflict checks, `revl audit`, dependency queries and
    the IR all compare the qualified string. No host, though, has an identifier
    containing `::` — Python, TypeScript, Java, Rust, Go and the wasm ABI all
    need one spelling for the emitted field/property/registry entry. This is
    that spelling, and it is the ONLY place a key becomes one.

    The rule: an unqualified key is returned UNCHANGED (so every program that
    uses no namespacing emits byte-identically to before), and a qualified key
    escapes each `_` of each segment to `_u`, then joins the segments on `__`:

        acme::greeter  ->  acme__greeter
        a::b__c        ->  a__b_u_uc
        a__b::c        ->  a_u_ub__c

    INJECTIVE, in three steps. (1) The per-segment escape is injective: every
    `_` in its image is followed by the `u` it was emitted from, so decoding is
    forced (`_u` -> `_`, any other character stands for itself). (2) Because of
    (1) a segment's image never ends in `_` and never contains `__`, so the
    segment list of an image is recovered exactly by splitting on `__` —
    `_host_key` is injective on qualified keys (the two examples above are
    distinct inputs landing on distinct images). (3) An unqualified key is
    unchanged and a qualified key's image always contains `__`, so the only
    residual collision is an unqualified key that already spells a mangled
    qualified one (`a__b` beside `a::b`). That pair is refused loudly by
    `_check_host_keys` at the top of `emit()` rather than aliased silently."""
    if KEY_NAMESPACE_SEP not in key:
        return key
    return "__".join(part.replace("_", "_u")
                     for part in key.split(KEY_NAMESPACE_SEP))


def _check_host_keys(ir: dict) -> None:
    """Refuse the one pair `_host_key` cannot separate (issue #1914): a
    qualified key and a flat key whose spelling is already its image. Refusing
    is the honest answer — the alternative is two distinct wiring identities
    silently resolving to one host field."""
    seen: dict = {}
    for component in ir.get("components") or []:
        for table in ("provides", "requires", "routes", "isolate", "intercept"):
            for key in (component.get(table) or {}):
                host = _host_key(key)
                first = seen.setdefault(host, key)
                if first != key:
                    raise EmitError(
                        f"provision keys {first!r} and {key!r} both spell the "
                        f"host identifier {host!r}: an unqualified key that "
                        f"already contains `__` collides with the mangled "
                        f"namespaced key. Rename one of them (issue #1914)."
                    )


def _mangle(name: str, extra: frozenset = frozenset()) -> str:
    """Rename a syntactically-valid identifier that collides with a *JS/TS*
    reserved word, so a valid revl identifier that happens to be a JS keyword
    (`class`, `function`, `new`, …) emits and RUNS instead of crashing at emit
    (roadmap item 165).

    The scheme is the A3 append-`_` rename `src/revl/lower.py::_safe_name` and
    `backends/java/emit.py::_fn_name` already use for revl-keyword bindings.
    It is a pure function of the name, so the declaration site and every use
    site (and the `_Scope.locals` membership checks, which store the mangled
    form) agree without threading a table around, and it must ALSO be
    INJECTIVE: two distinct revl identifiers may never land on one JS
    identifier.

    The naive "append `_` while the name is reserved" loop is a pure function
    but NOT injective: it maps `function` to `function_` and leaves the equally
    legal revl identifier `function_` alone, so both reach `function_` and the
    two bindings collide. Here that is a LOUD break (`node --check` reports
    "Identifier 'function_' has already been declared"), but on the python tier
    the same shape silently CAPTURES, so the rule is fixed identically on every
    tier rather than left to a downstream compiler that CI does not run.

    The injective rule: escape a name iff the name OR any name reachable from
    it by dropping trailing `_` is reserved, and escape it by exactly ONE `_`.
    Names whose underscore-stripped root is reserved shift up one rung of the
    `kw`/`kw_`/`kw__` ladder (`function` -> `function_`, `function_` ->
    `function__`), which is injective; every other name is returned unchanged
    and can never equal a shifted name, because a shifted name's root is
    reserved and an unchanged name's root is not. The output is never itself
    reserved: no member of `JS_RESERVED` ends in `_`.

    Only a name whose root is reserved can change, so no existing program that
    does not name a JS keyword (or, for the positions below, a scaffolding
    name) changes its emitted output. This is TARGET keywords only; the host
    roots stay routed through `host.<name>` in `_v3_var`.

    The emitter scaffolding (`EMITTER_RESERVED`) is folded into this same
    ladder, but ONLY at the roles in `_SCAFFOLDING_RENAMABLE_ROLES` — a
    binding or parameter, whose spelling is internal to the emitted module —
    where a user-chosen `host`/`ctx`/`Context` is RENAMED (`host` -> `host_`)
    rather than refused (erratum A3, issue #2132). At a property-key position
    it is neither renamed nor refused: a record field / service method name /
    field read is emitted VERBATIM, because that spelling is the wire key. It
    stays a loud refusal at `type name`/`service`/`component`/`extern
    name`/`secret name`/`ref symbol`/`requirement`/`provision key`/`case
    name`/`config field`, whose spelling is not internal (a `config field` key
    is written by two helpers, so only one of them could be relaxed — see
    `_raw_field`).

    `extra` is a second, POSITION-LOCAL reserved family that the same ladder
    must also respect (`JS_GLOBAL_RESERVED` at the one site where a case name
    becomes a module-scope binding, issue #1910). It joins the same escape, so
    the caller must pass it at ONE position of a name's life, never both: the
    ladder re-escapes the root it strips, so an already-escaped name handed
    back in would be escaped twice."""
    root = name
    while root:
        if root in JS_RESERVED or root in extra:
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


# The `_ident` roles whose spelling is INTERNAL to the emitted module: a local,
# a parameter, a capture, a loop/match/case binding, a fn name, or a read of one
# of those. A user-CHOSEN identifier in one of these positions may COLLIDE with
# the emitter scaffolding without any harm being possible, because nothing
# outside the module ever names it — so it is RENAMED by the same injective
# ladder `_mangle` already uses for JS keywords, instead of refused (erratum A3,
# issue #2132: "v1 defines a renaming scheme; frontend guarantees emitted-name
# safety").
#
# Every role NOT in this set keeps its refusal, because its spelling is NOT
# internal — it is a property key or a string the runtime resolves by name, so a
# rename would be a SILENT wrong lookup rather than a loud one:
#
#   "config field"    -> an object-literal key handed to `plug(root, C, {...})`
#   "requirement"     -> `ctx.<field>` / `_revl_route_<field>`
#   "provision key"   -> `root.<field>.<op>()`
#   "case name"       -> the ADT tag. The declaration/factory/match sites do go
#                        through `_ident`, but the CONSTRUCTION site emits the
#                        tag raw (`{ kind: <case> }`, `_expr` kind "adt"), so a
#                        rename here would not reach it. Measured: a case named
#                        a JS keyword (`static`) is already broken on ts for
#                        exactly that reason; a scaffolding-named case would join
#                        it. Fixing the construction site is a separate change.
#   "type name", "service", "component", "secret name",
#   "ref symbol"      -> a type/binding the emitter DERIVES from the name, or a
#                        name it also emits as a string; a rename needs a
#                        derivation-aware reservation (the still-open xfail in
#                        tests/test_cluster_c_emitter_hijack_553.py), not this
#                        ladder
#
# "extern name" left this list with issue #3127: an extern is bound inside the
# emitted module and nothing on the host resolves it by name, so `_ident`
# renames it through the module family (`_mangle_module`) instead.
#
# The injected type names (`RevlSecretShape`, `RevlResult`, `RevlActivation`,
# `RevlFrame`, `RevlSpawnHandle`, java's `Pool`/`Map`) are NOT in
# `EMITTER_RESERVED` and stay reserved through the backends that own them.
_SCAFFOLDING_RENAMABLE_ROLES = frozenset({
    "binding", "loop binding", "match bind",
    "capture", "inverse capture", "arrow parameter",
    "parameter", "parameter name", "extern parameter name",
    "lifecycle binding", "name", "function", "function name",
})


# Issue #3179: the roles that name a function-LOCAL value (a `let`, a
# parameter, a match/loop binder, a lambda parameter, a capture) and `local`,
# the read of one (`_v3_var` and the component-body `name` read). Such a name is
# a JS binding inside the emitted function, so a user `let revlI64 = ...` or a
# parameter named `undefined` would replace, in that function, the helper or
# global the emitted code calls for checked Int arithmetic, an index bound or an
# `Opt` test. These roles take the wider `_reserved_for_locals` family on top of
# the `_SCAFFOLDING_RENAMABLE_ROLES` ladder. Module-level names (`function`,
# `function name`, `name` at a fn-reference) are issue #3127 and keep their
# spelling; an `extern parameter name` keeps it too, because the verbatim `@ts`
# body refers to the parameter by its source spelling.
_LOCAL_ROLES = frozenset({
    "binding", "loop binding", "match bind", "capture", "inverse capture",
    "arrow parameter", "parameter", "parameter name", "lifecycle binding",
    "local",
})

# The non-`revl` names the emitted module binds at module scope through an
# import (`_runtime_imports`, `_emit_v1`/`_emit_v3` headers). The emitter's own
# helpers are covered by `_TS_HELPER_PREFIX_RE` and `TS_HELPER_NAMES`;
# backends/typescript/test_local_helper_shadow_ts.py emits a corpus and asserts
# every module-scope binding of the output is in this family, so a new helper
# or import cannot be added without it. vitest's `it` is the one import left
# out: it is only ever called around a `test` block at module scope, never
# from inside a body, so a local `it` cannot shadow it (see the `expect` note
# in src/revl/lower.py).
_TS_IMPORTED_NAMES = frozenset({
    "host", "Frame", "record", "uiCrossing", "uiCrossingAsync", "realmLabel",
    "spawn", "Context", "expect", "AsyncLocalStorage",
})

# Module-scope names a local cannot shadow (see `_TS_IMPORTED_NAMES`).
_TS_UNSHADOWABLE_IMPORTS = frozenset({"it"})

# Every emitted helper is spelled `revl<Upper>...`, `REVL_...`, `_revl...` or
# `_REVL_...`, so any user local of that shape is renamed (the issue's
# "any user name of the form `revl` + upper-case letter").
_TS_HELPER_PREFIX_RE = re.compile(r"^(?:revl[A-Z]|REVL_|_revl|_REVL)")

# The user's module-level value names of the document being emitted (fns,
# externs, components, ADT cases) and the rung `_mangle_local` escapes by, set
# by `emit`. A local named EXACTLY like one of them takes the spelling the
# module name's own read takes, because a read of that name cannot tell the
# local from the module binding (`_v3_var` resolves a module name first); the
# module binding's own collision with a helper or global is issue #3127.
_MODULE_NAMES: ContextVar[tuple] = ContextVar("_MODULE_NAMES", default=(frozenset(), 1))


def _module_scope(module: frozenset, cases: frozenset = frozenset()) -> tuple:
    """`(module, rung)` for `_MODULE_NAMES`. An escaped local gains `rung`
    trailing `_`, one more than any module name or its emitted spelling ends
    with, so an escaped local never lands on a module binding the same
    function may read. `rung` is 1 unless a module name ends in `_`, so a
    document whose module names do not is unaffected."""
    # every spelling a module name can be emitted under: the module family's
    # read/declaration spelling (issue #3127), and an ADT case's declaration
    # (which also escapes `JS_GLOBAL_RESERVED`)
    spelled = set(module) | {_mangle_module(n) for n in module} | {
        _mangle(n, EMITTER_RESERVED | JS_GLOBAL_RESERVED) for n in cases}
    tail = max((len(n) - len(n.rstrip("_")) for n in spelled), default=0)
    return (module, tail + 1)


def _reserved_for_locals(root: str) -> bool:
    """Whether a function-local binding spelled *root* would shadow a name the
    emitted code refers to bare inside that function (issue #3179)."""
    return (root in JS_GLOBAL_RESERVED or root in _TS_IMPORTED_NAMES
            or root in TS_HELPER_NAMES
            or _TS_HELPER_PREFIX_RE.match(root) is not None)


# Issue #3127: the same family, at MODULE scope. A top-level `fn`/extern/
# component binds a module-scope name, so a user `fn undefined` or
# `fn BigInt` replaced the JS global every other function in the emitted
# module reads bare: a `match` on an `Opt` compared against the user fn
# (`$revl_match_1 !== undefined` always true, so a `None` arm never fired),
# and the `length()` helper's `BigInt` returned the user fn's value. The
# module-scope names a user binding may take without changing host-visible
# behaviour are renamed (a fn or an extern); a `pub fn` and a `component` are
# resolved by the host under their source spelling (the placement spec names
# the component), so a collision there is REFUSED instead (see
# `_refuse_module_collision`).
_MODULE_NAME_ROLES = frozenset({"function", "function name", "module name", "name"})


def _module_reserved(root: str) -> bool:
    """Whether a module-scope binding spelled *root* would shadow a JS global,
    an emitted helper or a runtime import the emitted module reads bare
    (issue #3127)."""
    return (root in JS_GLOBAL_RESERVED or root in _TS_IMPORTED_NAMES
            or root in TS_HELPER_NAMES
            or _TS_HELPER_PREFIX_RE.match(root) is not None)


def _mangle_module(name: str) -> str:
    """`_mangle`'s injective ladder over the module family: JS keywords,
    `EMITTER_RESERVED` and `_module_reserved`. Declaration and every read go
    through here, so the two agree; a name outside the family is unchanged."""
    root = name
    while root:
        if (root in JS_RESERVED or root in EMITTER_RESERVED
                or _module_reserved(root)):
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


def _collides_with_module_name(name: str) -> bool:
    """Whether *name* (or a trailing-underscore root of it) is in the module
    family. A host-visible name that collides is refused, not renamed."""
    root = name
    while root:
        if _module_reserved(root):
            return True
        if not root.endswith("_"):
            break
        root = root[:-1]
    return False


def _refuse_module_collision(name: object, role: str, why: str) -> None:
    if isinstance(name, str) and _collides_with_module_name(name):
        raise EmitError(
            f"{role} {name!r} is spelled like {why}, which the emitted ts "
            f"module reads bare at module scope, and a {role} is resolved by "
            f"its source name: rename it (issue #3127)")


def _mangle_local(name: str, extra: frozenset) -> str:
    """`_mangle`'s injective ladder over the local family: JS keywords,
    `extra`, `EMITTER_RESERVED` and `_reserved_for_locals`. A name that IS one
    of the document's module-level names takes exactly the module read's
    spelling (see `_MODULE_NAMES`). Any other escaped name gains the
    document's `rung` of `_`, which no module spelling reaches. The family and
    the rung are fixed for one emit, so the map stays injective (a uniform
    suffix over a ladder is), and a declaration and every read of it agree
    because both go through here."""
    module, rung = _MODULE_NAMES.get()
    if name in module:
        return _mangle_module(name)
    root = name
    while root:
        if (root in JS_RESERVED or root in extra or root in EMITTER_RESERVED
                or _reserved_for_locals(root)):
            return name + "_" * rung
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


def _ident(name: object, role: str, extra: frozenset = frozenset()) -> str:
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise EmitError(f"invalid {role} identifier: {name!r}")
    if role in _MODULE_NAME_ROLES:
        # A module-level fn/call read takes the module family (issue #3127).
        # A `pub fn`'s host-visible spelling is refused separately, in
        # `_emit_ts_functions`; every other module fn is internal and moves one
        # rung clear of the global/helper it would shadow.
        return _mangle_module(name)
    if role in _LOCAL_ROLES:
        return _mangle_local(name, extra)
    if role == "extern name":
        # An extern is bound inside this module (its config/secret/ref
        # machinery keys on the declaration, not on the emitted spelling), so
        # it takes the module family like a fn (issue #3127).
        return _mangle_module(name)
    if role in _SCAFFOLDING_RENAMABLE_ROLES:
        # `EMITTER_RESERVED` joins the ladder as a position-INDEPENDENT family:
        # it is passed at the declaration AND at every use, so the two agree by
        # construction (`host` -> `host_`, and the user's own `host_` ->
        # `host__`, which keeps the ladder injective), which is why this cannot
        # be a one-position `extra` like `JS_GLOBAL_RESERVED`. Pure, so a
        # program that binds no scaffolding name emits byte-identically to
        # before.
        return _mangle(name, extra | EMITTER_RESERVED)
    if name in EMITTER_RESERVED:
        raise EmitError(
            f"{role} identifier collides with emitter scaffolding: {name!r}"
        )
    return _mangle(name, extra)


def _method_ident(name: object) -> str:
    """The one spelling of a service method's name, at every site: the
    interface member, the provided object's method, and every call through a
    required service, a lifecycle `call` or a replayed compensation (issue
    #1512).

    It is the contract name, verbatim. A JS/TS reserved word is a legal
    PROPERTY name (`{ delete(x) { .. } }` and `s.delete(x)` both parse), so a
    method name needs no rename, and the bridge, the router and every other
    dispatcher that looks a method up by its contract string finds it. The
    definition used to go through `_ident`, which renamed `delete` to
    `delete_` and then looked the renamed spelling up in the service, so 25
    reserved words were refused ("method 'delete_' is not declared by service
    'S'"); a call site renamed the same way and the interface did not. The
    injective ladder shifted `delete_` to `delete__`, so those names were
    refused as well. The interface member is quoted for a reserved word by
    `_prop_key`, because a bare `new(..)` in an interface is a construct
    signature, not a method named `new`.

    Validation is `_raw_field`'s: the identifier shape, and the emitter
    scaffolding names refused for a `config field` only — a method name is a
    property key, so `host`/`ctx` are legal members (`{ host(x) { .. } }` and
    `s.host(x)` both resolve) and only `config field` still refuses."""
    return _raw_field(name, "method")


def _raw_ident(name: object, role: str) -> str:
    """Validate a user identifier and return it VERBATIM (no mangling). For a
    name emitted as a string literal the runtime dispatches or indexes by its
    source spelling — an event's name and its idempotency key (item 130 Slice 5)
    — where `_mangle`ing would break the lookup. Mirrors the py emitter's
    validate-without-rename `_ident`."""
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise EmitError(f"invalid {role} identifier: {name!r}")
    return name


def _string(value: str) -> str:
    # json.dumps produces a valid TS double-quoted string literal.
    return json.dumps(value)


def _comment_text(value: object) -> str:
    """Author text made safe for the inside of an emitted COMMENT.

    Every other lexical context this emitter puts author text into has an
    escape mechanism: `_string`/`_literal` go through `json.dumps`,
    `_template_text` neutralises a template literal's `\\`/`` ` ``/`${`, and
    `_ident`/`_raw_field` reject anything that is not an identifier outright.
    A COMMENT has none: there is no escape syntax inside `/* */` or after
    `//`, so the only way to keep author text inside one is to break the
    character sequences that END it.

    Two sequences end a comment, and both are broken here:

    * A line terminator ends a `//` comment. CR, LF and the Unicode line
      separators U+2028/U+2029/U+0085 collapse to a space, the same rule
      `revl.import_openapi._comment_safe` applies for the same reason.
    * `*/` ends a `/* */` comment. A backslash is inserted between the two
      characters (`*\\/`), which is inert text inside a comment. `/*` is
      broken the same way: JS block comments do not nest, so a stray `/*`
      is harmless to the compiler, but it derails editors and doc tooling
      and costs nothing to neutralise.

    Neither substitution can manufacture the sequence the other breaks. Both
    only ever INSERT a backslash between two characters that were already
    adjacent; no `*` and no `/` is ever added, and the inserted backslash
    separates rather than joins. `str.replace` leaves no occurrence behind
    (a match consumes one `*` and one `/`, so it can never swallow half of a
    later pair), so after the first call no `*/` remains, and the second call
    cannot create one.

    `selfhost/emit_ts.rvl`'s `comment_text` is the same two substitutions in
    the same order: the two emitters are held to byte agreement, so the escape
    has to be one algorithm, not two that happen to agree on the corpus.

    Why this matters: without it, a `config` field whose default carried a
    `*/` ended the `/** default: ... */` line in `_config_interface` early
    and left the rest of the default in CODE POSITION in the emitted module.
    `json.dumps` escapes quotes and backslashes, which is everything a string
    literal needs and nothing a comment needs — routing author text through a
    literal escaper is not the same as routing it through a comment escaper,
    and this is the one context where the difference is the whole thing.
    """
    text = _COMMENT_LINE_BREAK_RE.sub(" ", str(value))
    return text.replace("*/", "*\\/").replace("/*", "/\\*")


def _prop_key(name: object, role: str) -> str:
    """A record PROPERTY KEY as it appears in an object literal or interface.

    A JS reserved word is emitted as its RAW quoted key (`"function":`), NOT
    the `_mangle`d bare identifier (`function_:`), so the key a revl-declared
    record carries at runtime is the SAME string a dynamic JSON value carries
    (item 279). `_mangle` is right for bindings — where revl controls both the
    declaration and every use — but a record field also has to match runtime
    data that a `json_parse` produced with the unrenamed key, so the two
    representations must agree on the raw word. A non-reserved, valid-identifier
    name stays a bare key, so no existing program changes its output.

    A property key is therefore NEVER `_mangle`d — not even the injective
    ladder shift (`function_` -> `function__`). The key has to be the raw revl
    field name whatever that name is, because that is the string the runtime
    value is keyed by; a shifted key would read a field that does not exist.
    Keeping the key raw is also what keeps the field space injective here: raw
    is the identity, and distinct revl fields stay distinct keys."""
    if isinstance(name, str) and name in JS_RESERVED:
        return _string(name)
    return _raw_field(name, role)


def _raw_field(name: object, role: str) -> str:
    """Validate a record FIELD name and return it verbatim.

    Same validation as `_ident` (shape) minus the `_mangle` rename, which a
    field name must not get: the emitted key has to stay the raw revl field
    name so it matches the runtime key (item 279).

    It also does NOT apply `EMITTER_RESERVED` (A3, issue #2132) — with ONE
    exception, `config field`. A record field is a PROPERTY KEY, and the
    property-key namespace is disjoint from the emitter's binding namespace:
    the scaffolding names (`host`, `Context`, `ctx`, `config`, `rawConfig`) are
    a module-scope import or a closure parameter, never a property, so
    `type Rec = { host: Str }` emits `host: string` and `r.host` with no
    collision — measured, and `host`/`ctx` are ordinary domain nouns a user is
    entitled to spell. Refusing them here made the field position the one A3
    cell that could not be renamed away: the frontend escapes a *binding*, but
    a field name IS the emitted wire key, so renaming it would silently change
    the key a consumer reads (a consumer renamed a field `ctx` ->
    `context_tokens` and its published JSON key moved with it). Keeping the
    reservation only in `_ident` keeps the documented safety net exactly where
    it is real — a binding or parameter that would shadow the scaffolding —
    while a field, a method name and a field read stay verbatim.

    `config field` is the exception and stays REFUSED. Unlike a record field,
    the ts config field's key is written by two different helpers: this one for
    the declared interface (`<C>Config`) and `_ident` for the `load … with {…}`
    literal key (`:5397`). Relaxing only the declaration would emit an interface
    whose key the literal never supplies, so the honest posture is the loud
    refusal it has always been — the same one java's config field keeps.

    `_method_ident` shares this validation: a method name is a property name
    too, and a JS reserved word is quoted by `_prop_key` rather than renamed."""
    if not isinstance(name, str) or not IDENT_RE.match(name):
        raise EmitError(f"invalid {role} identifier: {name!r}")
    if role == "config field" and name in EMITTER_RESERVED:
        raise EmitError(
            f"{role} identifier collides with emitter scaffolding: {name!r}"
        )
    return name


def _member(target: str, name: object, role: str, *, optional: bool = False) -> str:
    """Read property `name` off `target`.

    A JS reserved word is reached through a bracket access with the raw key
    (`obj["function"]`), the counterpart to `_prop_key`: it targets the same
    unrenamed key, so it reaches both a revl-declared record and a dynamic
    JSON value whose runtime key is the raw word (item 279). Bare dot access
    is kept for every ordinary field, so no existing program changes.

    The dot path goes through `_raw_field`, not `_ident`: a field READ must
    name the same raw key `_prop_key` wrote, so it must not pick up `_mangle`'s
    injective ladder shift either."""
    if isinstance(name, str) and name in JS_RESERVED:
        bracket = f"?.[{_string(name)}]" if optional else f"[{_string(name)}]"
        return f"{target}{bracket}"
    dot = "?." if optional else "."
    return f"{target}{dot}{_raw_field(name, role)}"


def _literal(value: object) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        # An `Int` literal is a BigInt literal. The frontend lexes `1.5`/`1e10`
        # to a python float and `123` to a python int (lexer.py), so the two
        # literal types stay distinguishable all the way down and `123` never
        # renders as a `number` that silently loses precision past 2^53.
        return f"{value}n"
    if isinstance(value, float):
        # A `Float` literal stays IEEE 754 binary64. `json.dumps` keeps the
        # decimal point (`2.0`, not `2`), which is what stops a whole-valued
        # Float literal from being read back as an integer.
        return json.dumps(_finite_float(value))
    if isinstance(value, str):
        return _string(value)
    raise EmitError(f"unsupported literal: {value!r}")


def _float_literal(value: object) -> "str | None":
    """A numeric literal rendered as a JS `number`, or None if not numeric.

    `Int` widens to `Float` in revl (`1.5 + 2` type-checks), and the IR does
    not say *which* operand widened — only that the operation is a Float one.
    Rendering an int-valued literal in a Float position as `2` rather than `2n`
    is what keeps that common case free of a conversion nobody wrote.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return json.dumps(value)


def _json(value: object) -> str:
    """Serialize an IR metadata object as a TS object/array literal.

    The IR guarantees that realm/intercept metadata is plain JSON (static
    literals per docs/design-v2-realms.md), so ``json.dumps`` emits a valid
    TypeScript literal expression.
    """
    return json.dumps(value)


def _template_text(text: str) -> str:
    """Escape literal text for inclusion in a template literal."""
    return text.replace("\\", "\\\\").replace("`", "\\`").replace("${", "\\${")


class _Scope:
    """Names visible to expressions at one point in a body."""

    def __init__(self, component: dict):
        self.component = component
        # issue #1914: a `req` IR node names a requirement by its BINDING, so
        # this table is keyed by the binding and `req_keys` maps it to the
        # host spelling the runtime knows the key by (its `ctx.<field>` member,
        # and the key the provider registered). Both are the raw key for an
        # unqualified key, so a program that uses no namespacing is unchanged.
        requires_raw: dict = component.get("requires") or {}
        self.requires: dict = {
            _key_binding(key): service for key, service in requires_raw.items()
        }
        self.req_keys: dict = {
            _key_binding(key): _host_key(key) for key in requires_raw
        }
        self.config_fields = {f["name"] for f in component.get("config") or []}
        self.locals: set[str] = set()
        # item 167: routed requires (item 162's `routes` IR) — read through a
        # per-key router proxy the apply() builds, not a single-realm committed
        # view (see the `req` branch of `_expr`).
        self.routes: dict = component.get("routes") or {}
        # a body reference names a requirement by its BINDING; `routes` names
        # it by its wiring key, so map one to the other (issue #1914)
        self.route_of: dict = {_key_binding(key): key for key in self.routes}

    def child(self) -> "_Scope":
        child = _Scope.__new__(_Scope)
        child.component = self.component
        child.requires = self.requires
        child.req_keys = self.req_keys
        child.config_fields = self.config_fields
        child.locals = set(self.locals)
        child.routes = self.routes
        child.route_of = self.route_of
        return child

    def bind(self, name: str) -> str:
        name = _ident(name, "binding")
        if name in self.locals:
            raise EmitError(f"rebinding of {name!r} (bindings are single-assignment)")
        self.locals.add(name)
        return name


def _pinned_arrow(step: dict, slot: str, arrow: str) -> str:
    """`arrow`, with the derived inverse's mutable method-locals bound BY VALUE
    (docs/closures.md; `<slot>_captures`, computed by
    `src/revl/lower.py::_pin_inverse_captures`).

    An `undo` runs at teardown, long after the method returned, and a JS closure
    reads the enclosing `let` BINDING — so a `var` the body reassigns after the
    effect registered would move the value the inverse acts on. The snapshot is
    the same IIFE-around-the-arrow the `captures` path above uses, and for the
    same reason a default parameter cannot spell it in JS: a parameter
    initialiser's right-hand side resolves to the parameter itself and hits the
    TDZ. Wrapping the arrow (never its BODY) evaluates each name once, where the
    effect registers; wrapping the body would re-read the rebound `var` on every
    call.

    Returns `arrow` untouched when the lowering found nothing to pin, so a body
    without one emits byte-identically."""
    names = [_ident(n, "inverse capture") for n in step.get(f"{slot}_captures") or []]
    if not names:
        return arrow
    bound = ", ".join(f"{n}: any" for n in names)
    return f"(({bound}) => {arrow})({', '.join(names)})"


# Expression kinds that never need parentheses when used as a call target.
# `call`/`field`/`index` targets are parenthesised unless atomic; the
# component dialect and the 2.0 dialect each have their own atomic set
# (`_V3_ATOMIC_KINDS` is defined further down). The one renderer checks
# whichever set fits the branch's shape.
_ATOMIC_KINDS = {"name", "config", "req", "call", "host", "instance-get"}

# The component (v1) dialect owns these kinds: `req`/`config`/`name` resolve
# against the component scope, and `host`/`format` are component-only
# spellings. `call` is deliberately NOT listed — it exists in *both* dialects
# with different shapes (component `target`/`method` vs 2.0 `callee`/`args`),
# so the single renderer dispatches it on SHAPE, never on kind.
_COMPONENT_ONLY_KINDS = {"req", "config", "name", "host", "format"}


def _fn_call(node: dict, ctx: "_Ctx") -> str:
    """`{"kind": "fn", "name": ..., "args": [...]}` — a call to a top-level
    `fn` or `extern`.

    This is how the component lowering spells a call that a 2.0 `fn` body
    spells as a `call` node with a `var` callee (src/revl/lower.py). One
    renderer now covers both dialects, so the kind is enough here; the args
    render through the same `_expr`.
    """
    raw_name = node.get("name")
    if raw_name not in ctx.function_names and raw_name not in ctx.extern_names:
        raise EmitError(
            f"call to unknown function {raw_name!r} — no `fn` or `extern` of "
            f"that name is declared in this document"
        )
    name = _ident(raw_name, "function")
    args = ", ".join(_expr(arg, ctx) for arg in node.get("args") or [])
    call = f"{name}({args})"
    if node.get("name") in ctx.compensated:
        return _declared_call(node, call, ctx)
    # async extern call (roadmap item 80, docs/design/async-extern.md §5):
    # await it, parenthesized so it stays atomic in a larger expression. The
    # frontend admits such a call only inside an async provide method, so
    # `in_async` must hold — otherwise the checker is wrong and this crashes
    # honestly rather than emitting an un-awaited Promise into a sync function.
    if name in ctx.async_names and node is not ctx.start_node:
        if not ctx.in_async:
            raise EmitError(
                f"async extern `{name}` called outside an async context — the "
                f"frontend async-coloring check should have refused this (A1)"
            )
        return f"(await {call})"
    return call


def _declared_call(node: dict, call: str, ctx: "_Ctx") -> str:
    """A call to an extern that declares its own `compensate` (issue #1511).

    An `emit` statement's own call renders bare: the statement registers the
    compensation itself, at every site (`_emit_compensations`, issue #1592),
    and `_emit_ctx` marks that one node. Every OTHER position inside a provide
    method (a `let`, a `return`, an argument, a nested operand) renders as
    `<frame>.declared(<call>, <crossing>, <method>, () => <offset>)`: the call
    runs first, and only once it returns does `Frame.declared` park the offset
    with `compensationMethod`, the same entry a method-body `emit` makes. A call
    that throws registers nothing. Any other component position has no frame
    to register on and is refused by name. Outside a component (a pure `fn` or
    a `test`) there is no activation to abort, so nothing is owed."""
    name = node.get("name")
    if ctx.declared_statement is node:
        return call
    if ctx.comp_frame is not None and name in ctx.ui_externs:
        # issue #1369: a computer-use extern's `uiCrossing` wrapper registers
        # its declared compensation in the call scope, so the site does not
        return call
    if ctx.comp_frame is not None:
        ctx._counter[0] += 1
        site = f"{ctx.comp_site or 'provide'}#{ctx._counter[0]}"
        comp = ctx.compensated[name]["compensate"]
        method = _call_method_name(comp)
        crossing = _crossing_literal(method, method, [], site)
        pure = ctx.with_scope(None)
        pure.comp_frame = None
        offset = _expr(comp, pure)
        return (f"{ctx.comp_frame}.declared({call}, {crossing}, "
                f"{_string(method)}, () => {offset})")
    if ctx.component_scope is None:
        return call
    raise EmitError(
        f"extern `{name}` declares a `compensate`, and the ts tier registers it "
        f"only at an `emit` statement or inside a provide method; this call is "
        f"in neither (issue #1511)")


def _is_float_expr(node: object) -> bool:
    """Is this expression *syntactically* certain to be a `number`?

    Only what the node itself proves: a Float literal, a `/` (true division
    always yields Float), or a Float-annotated arithmetic node. Everything else
    answers False, which costs a `Number(...)` that is the identity on a value
    that was already a `number`. The emitter has no type environment, so this
    is deliberately a proof, not an inference.
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind == "lit":
        value = node.get("value")
        return isinstance(value, float) and not isinstance(value, bool)
    if kind == "bin":
        return node.get("op") == "/" or node.get("operands") == "Float"
    if kind == "un":
        return node.get("op") == "-" and _is_float_expr(node.get("operand"))
    return False


def _float_operand(node: object, ctx: "_Ctx", expr=None) -> str:
    """Render *node* so the result is a JS `number`.

    Two things arrive in a Float position: an actual Float, and an `Int` that
    revl widened into it (`compatible("Float", "Int")` is true, so `1.5 + 2`
    type-checks). BigInt and number do not mix in JS — `1n + 1` is a TypeError
    — so the Int side has to convert, and the IR says the *operation* is a
    Float one without saying which side widened.

    A numeric literal is re-rendered as a `number` (`2`, not `2n`); anything
    already provably Float is left alone; everything else goes through
    `Number()`, which is exactly the identity on a `number`.

    `expr` is the operand renderer and defaults to `_expr`; the Temporal sink
    shares this function and passes its own `_t_expr` so a `config` read or a
    crossing call inside a Float operand keeps its workflow shape (issue #3874).
    """
    if isinstance(node, dict) and node.get("kind") == "lit":
        rendered = _float_literal(node.get("value"))
        if rendered is not None:
            return rendered
    render = _expr if expr is None else expr
    rendered = render(node, ctx)
    return rendered if _is_float_expr(node) else f"Number({rendered})"


# item 397: a compare-and-set host verb (`insert_if_absent`) whose site-spelled
# `undo` must be RESULT-GUARDED, registered only when the CAS actually
# inserted. A `false` CAS (key already present) inserted nothing, so its inverse
# is the identity; replaying `remove(k)` at teardown would delete the WINNING
# claimant's entry, the exact corruption single-use exists to prevent. Mirrors
# backends/python/emit.py and backends/go/emit.py, which guard the same way.
_MAP_CAS_VERBS = frozenset({"insert_if_absent"})


def _is_map_cas(acquire: object) -> bool:
    """Whether an acquisition node is a result-guarded map CAS (item 397)."""
    return (isinstance(acquire, dict) and acquire.get("kind") == "call"
            and acquire.get("method") in _MAP_CAS_VERBS)


def _int_as_number(node: object, ctx: "_Ctx") -> str:
    """Render an `Int`-typed expression as the JS `number` an index/count API
    needs. `xs[i]`, `slice`, `charAt` and `repeat` all take a `number` on the
    host side while revl types the argument `Int`, so the conversion belongs
    here rather than in every caller."""
    if isinstance(node, dict) and node.get("kind") == "lit":
        value = node.get("value")
        if isinstance(value, int) and not isinstance(value, bool):
            return json.dumps(value)
    return f"Number({_expr(node, ctx)})"


def _stream_head(node: object, ctx: "_Ctx") -> str:
    """The stream a `subscribe` acquires: a plain source, or a `merge(a, b)`
    fan-in (item 130 Slice 3). Recursive, because a merged stream is itself a
    stream. Every link is a DERIVED stream owned by the subscription, so
    `close` unwinds the whole chain off the ONE bracket the subscribe
    registers, leaving each plain source to its own (mirrors
    backends/python/emit.py `_ComponentEmitter._stream_head`)."""
    if isinstance(node, dict) and node.get("kind") == "stream-merge":
        args = ", ".join(_stream_head(src, ctx)
                         for src in node.get("sources") or [])
        return f"host.Stream.merge({args})"
    return _expr(node, ctx)


def _binop(node: dict, ctx: "_Ctx", expr=None) -> str:
    """Render one `bin` node: the binary-operator arm of `_expr`, which is
    this file's one expression dispatcher. `ctx` is passed through to the
    operand renderings.

    `expr` is the operand renderer and defaults to `_expr`; the Temporal sink
    shares this function and passes its own `_t_expr`, so an operand keeps its
    workflow shape (a `config` read, a crossing activity call) while the
    OPERATOR semantics — the Int bound that traps, structural equality, true
    division — are exactly this tier's (issue #3874)."""
    render = _expr if expr is None else expr
    if node.get("op") == "??":
        return f"({render(node['left'], ctx)} ?? {render(node['right'], ctx)})"
    # revl has ONE equality and it is structural (syntax-2.0 §3.4). JS `===`
    # is identity for objects and arrays, so lowering to it made
    # `{a: 1} == {a: 1}` and `[1] == [1]` false on this tier and true on
    # python — a silent wrong answer, not a refusal. Java already did this
    # correctly via `Objects.equals`; `revlEq` is the same idea.
    if node.get("op") in _TS_EQUALITY_OPS:
        left = render(node["left"], ctx)
        right = render(node["right"], ctx)
        if _ts_strict_equality(node):
            op = "===" if node["op"] in ("==", "===") else "!=="
            left = _ts_widened_literal(node["left"], left)
            right = _ts_widened_literal(node["right"], right)
            return f"({left} {op} {right})"
        call = f"revlEq({left}, {right})"
        return call if node["op"] in ("==", "===") else f"(!{call})"
    op = _TS_V3_BIN_OPS.get(node.get("op"))
    if op is None:
        raise EmitError(f"unsupported binary operator {node.get('op')!r}")
    operands = node.get("operands")
    if operands == "Str" and op in ("<", ">", "<=", ">="):
        # `Str` ordering is lexicographic by CODE POINT (docs/strings.md),
        # the same unit `length`/`charAt`/`slice` count in. JS `<` on a
        # string compares UTF-16 CODE UNITS, which agrees only below
        # U+FFFF: `"￿" < "\u{10000}"` is `false` here and `true` on
        # python, go and rust, because the astral scalar begins with the
        # high surrogate U+D800. `revlStrCmp` compares scalars.
        return (f"(revlStrCmp({render(node['left'], ctx)}, "
                f"{render(node['right'], ctx)}) {op} 0)")
    if op == "/":
        # `/` is TRUE division and yields Float even on two Ints
        # (docs/arithmetic.md), so both sides become `number` whatever they
        # were. That keeps it IEEE: a zero divisor gives Infinity/NaN — a
        # *value*, never a throw — where BigInt `/` would raise RangeError.
        # `Number()` on a bigint past 2^53 rounds; that is inherent to a
        # binary64 result and is the same rounding rust's `as f64` does.
        return (f"({_float_operand(node['left'], ctx, render)} / "
                f"{_float_operand(node['right'], ctx, render)})")
    if operands == "Float":
        # A Float operation: every operand is a `number`, including an Int
        # that widened into it.
        return (f"({_float_operand(node['left'], ctx, render)} {op} "
                f"{_float_operand(node['right'], ctx, render)})")
    left, right = render(node["left"], ctx), render(node["right"], ctx)
    if op in ("+", "-", "*") and operands == "Int":
        # Int is bounded 64-bit and overflow TRAPS (docs/arithmetic.md).
        # BigInt is arbitrary precision, so — exactly like python — this
        # tier has to *impose* the bound rather than detect it; without the
        # check a program that faults on rust/java/go would quietly grow a
        # 65-bit value here. Inside a function body the range test is
        # written inline (issue #2904, `_inline_i64`).
        return _bounded_i64(f"{left} {op} {right}", ctx)
    if op in ("+", "-", "*") and operands == "Int32":
        # Int32 is a `number`; the double result holds the exact i32 product
        # up to 2^53, so `revlI32` only has to re-impose the 32-bit bound
        # (docs/arithmetic.md).
        return f"revlI32({left} {op} {right})"
    # `%` on two bigints is already the TRUNCATED remainder (sign of the
    # dividend), which is what `%` means (§0), and it throws RangeError on
    # a zero divisor — the fault every tier gives for integer remainder at
    # zero, where the old `number` lowering returned NaN.
    return f"({left} {op} {right})"


def _expr(node: object, ctx: "_Ctx") -> str:
    """The single expression renderer for both of revl's IR dialects.

    revl mixes two expression dialects inside one component body: the v1
    "component" dialect (`req`, `config`, `host`, `format`, and a `call`
    shaped `target`/`method`) and the 2.0 dialect (`var`, `bin`, `un`,
    `field`, `index`, `builtin`, `if`, `arrow`, `match`, `interp`, ADTs,
    `??`, and a `call` shaped `callee`/`args`). These used to be two functions
    that fell through to each other; the fall-through read the wrong child on
    any kind that lived in both dialects. This renderer owns every kind, and
    for the kinds that exist in both it dispatches on the presence of
    distinguishing keys (SHAPE) — never on the kind alone.

    `ctx.component_scope` is the component `_Scope` while rendering a component
    or method body and None in a pure 2.0 fn/test body; the component-only
    kinds require it and refuse clearly when it is absent (a tier limit is an
    explicit refusal, not a silent fall-through).
    """
    if ctx.hoisted and id(node) in ctx.hoisted:
        return ctx.hoisted[id(node)]
    if not isinstance(node, dict) or "kind" not in node:
        raise EmitError(f"malformed expression: {node!r}")
    # An implicit Int -> Float coercion site (docs/arithmetic.md): Int is a
    # bigint here and Float a number, so without the conversion `ident(3)`
    # did not just disagree across tiers — it computed the wrong answer
    # (`3n === 3` is false). The frontend marker makes the coercion emit-able.
    if node.get("widen") == "Float":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"Number({_expr(inner, ctx)})"
    # An Int32 -> Int widening site (docs/arithmetic.md): Int32 is a `number`
    # and Int a `bigint`, and the two never mix in JS, so the lossless widening
    # is spelled `BigInt(...)` exactly where the frontend marked it.
    if node.get("widen") == "Int":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"BigInt({_expr(inner, ctx)})"
    kind = node["kind"]
    scope = ctx.component_scope

    if kind == "start":
        # issue #3968: `let t = start <call>`. The call renders as it would
        # when awaited, minus its own seed (`start_node`): the unsettled
        # Promise goes to the activation frame, which runs it as a task it
        # owns. Its arguments keep their seeds, so an async call among them
        # is awaited by the body before the task starts.
        # `_method_body_needs_frame` guarantees the frame exists.
        if ctx.comp_frame is None:
            raise EmitError("a `start` node outside a provide-method body is not lowerable")
        call = node.get("inner")
        view = ctx.with_scope(scope)
        view.start_node = call
        # The frame makes the call itself (a thunk), inside the task's own
        # async context. The arguments are the body's: unless they are all
        # literals, the body evaluates them first, left to right (they may
        # await, or fault, as on the py tier), and hands them in.
        args = call.get("args") or []
        rendered = [_expr(arg, view) for arg in args]
        hoist = any(arg.get("kind") != "lit" for arg in args)
        if hoist:
            names = [f"$revl_a{index}" for index in range(len(args))]
            view.hoisted = {id(arg): name for arg, name in zip(args, names)}
        thunk = f"() => {_expr(call, view)}"
        start = f"{ctx.comp_frame}.start({thunk}, {_string(node.get('label'))})"
        if not hoist:
            return start
        params = ", ".join(f"{name}: any" for name in names)
        return f"(({params}) => {start})({', '.join(rendered)})"

    # ---- kinds shared by both dialects (rendered identically) ----
    if kind == "lit":
        return _literal(node.get("value"))

    if kind in ("decode", "encode"):
        # issue #3611: the runtime codec, handed the record/variant table the
        # type reaches (a JSON literal: the specs are names and type strings)
        type_name = node.get("type") or ""
        table = json.dumps(_codec_types(type_name, ctx.types))
        fn = "revlDecode" if kind == "decode" else "revlEncode"
        return f"{fn}({_expr(node.get('value'), ctx)}, {_string(type_name)}, {table})"

    if kind == "fn":
        return _fn_call(node, ctx)

    if kind == "record":
        fields = ", ".join(
            f"{_prop_key(k, 'record field')}: {_expr(v, ctx)}"
            for k, v in node.get("fields") or []
        )
        return "{" + fields + "}"

    if kind == "record_update":
        # functional record update (docs/records.md §2): spread the base,
        # then let the updated fields override it — a fresh object either way
        base = _expr(node.get("base"), ctx)
        overrides = ", ".join(
            f"{_prop_key(k, 'record field')}: {_expr(v, ctx)}"
            for k, v in node.get("updates") or []
        )
        return "{ ..." + base + (f", {overrides}" if overrides else "") + " }"

    if kind == "list":
        return "[" + ", ".join(_expr(item, ctx) for item in node.get("items") or []) + "]"

    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map)
        return "new Map()"

    if kind == "adt":
        # tagged ADT value (Result / user variant): `{ kind: "Ok", value: x }`
        # or `{ kind: "Missing" }`. Opt is not tagged (value | undefined).
        case = _string(node["case"])
        args = node.get("args") or []
        if args:
            return f"{{ kind: {case}, value: {_expr(args[0], ctx)} }}"
        return f"{{ kind: {case} }}"

    if kind == "call":
        # THE dangerous kind: `call` exists in both dialects with different
        # shapes, so it is dispatched on SHAPE, never on kind. The component
        # form carries `target`/`method` (a method call on a service); the 2.0
        # form carries `callee`/`args` (a first-class call). A v3-shaped call
        # reaches component positions too (the `Some(..)` the frontend injects
        # for `T` -> `Opt[T]` is one). Keying on kind alone once read `method`
        # off a v3 call and reported the resulting `None` as a bad identifier
        # (docs/conformance.md names this as the split's real failure).
        if "target" in node:
            target = node.get("target")
            method = _method_ident(node.get("method"))
            target_ts = _expr(target, ctx)
            if not (isinstance(target, dict) and target.get("kind") in _ATOMIC_KINDS):
                target_ts = f"({target_ts})"
            args = ", ".join(_expr(arg, ctx) for arg in node.get("args") or [])
            rendered = f"{target_ts}.{method}({args})"
            # item 141 await-seed: an emission of an async service op — through a
            # req key (`emit agent.run_in(...)`) — returns a Promise on this
            # tier. Await it wherever it lands in an async body: not only a
            # statement/return, but a NESTED expression position such as a
            # ternary arm, so no Promise leaks un-awaited (e.g. `${reply}` in a
            # template). `in_async` distinguishes the async provide method (and
            # async arrow, which renders `async (…) => …` and so may await) from
            # a sync body, whose in_async is False and where an async op cannot
            # appear (the frontend colours it).
            scope = ctx.component_scope
            if ctx.in_async and not ctx.in_arrow and node is not ctx.start_node \
                    and isinstance(target, dict) \
                    and target.get("kind") == "req" and scope is not None \
                    and (scope.requires.get(target.get("name")), method) in ctx.async_ops:
                return f"(await {rendered})"
            return rendered
        callee_node = node.get("callee")
        callee = _expr(callee_node, ctx)
        if not (isinstance(callee_node, dict) and callee_node.get("kind") in _V3_ATOMIC_KINDS):
            callee = f"({callee})"
        args = ", ".join(_expr(arg, ctx) for arg in node.get("args") or [])
        call = f"{callee}({args})"
        # async extern call (roadmap item 80, docs/design/async-extern.md §5):
        # await it, parenthesized so it stays atomic inside a larger expression
        # (`f(x) + 1` -> `(await f(x)) + 1`). The frontend admits such a call
        # only inside an async provide method, so `in_async` must hold — if it
        # does not the checker is wrong, and this crashes honestly rather than
        # emitting an un-awaited Promise into a sync function.
        if isinstance(callee_node, dict) and callee_node.get("kind") == "var" \
                and node is not ctx.start_node \
                and (callee_node.get("name") in ctx.async_names
                     or callee_node.get("name") in ctx.async_locals):
            if not ctx.in_async:
                raise EmitError(
                    f"async callable `{callee_node.get('name')}` called outside an "
                    f"async context — the frontend async-coloring check should "
                    f"have refused this (A1)"
                )
            return f"(await {call})"
        return call

    # ---- component (v1) dialect kinds — each needs a component scope ----
    if kind in _COMPONENT_ONLY_KINDS:
        if scope is None:
            raise EmitError(
                f"{kind!r} expression is only valid inside a component or "
                f"method body, but no component scope is in effect"
            )
        if kind == "name":
            name = _ident(node.get("id"), "local")
            if name not in scope.locals:
                raise EmitError(
                    f"reference to unbound name {name!r} in component "
                    f"{scope.component.get('name')!r}"
                )
            return name
        if kind == "config":
            field = node.get("field")
            if field not in scope.config_fields:
                raise EmitError(
                    f"reference to undeclared config field {field!r} in component "
                    f"{scope.component.get('name')!r}"
                )
            # The runtime `config` object is keyed by the RAW field name — that
            # is the key the `applyConfigDefaults` spec and the `<Comp>Config`
            # interface carry (`_config_interface` / the spec below both go
            # through `_prop_key`). A JS reserved word (`static`, `delete`, `in`,
            # …) is a legal revl config field but, if `_mangle`d only here, this
            # read named `config.static_` while the value lived under `static`,
            # so the field always read `undefined` and a supplied value — a
            # security flag among them — was silently dropped. Reading through
            # `_member` uses the SAME raw key (bracket form for a reserved word),
            # so the read reaches the value that was actually stored.
            return _member("config", field, "config field")
        if kind == "req":
            name = node.get("name")
            if name not in scope.requires:
                raise EmitError(
                    f"reference to undeclared requirement {name!r} in component "
                    f"{scope.component.get('name')!r} (G1)"
                )
            # item 167: a routed require reads through its router proxy, which
            # re-resolves a live per-realm worker on every call (failover). The
            # proxy is a local the apply() built; a provide-method's
            # `<key>.<op>(…)` closes over it.
            route = scope.route_of.get(name)
            if route is not None:
                return f"_revl_route_{_ident(_host_key(route), 'requirement')}"
            # Committed-view access: resolved through the fiber's snapshot, so
            # it stays readable during this component's own teardown (R3).
            return (f"ctx.{_ident(_host_key(scope.req_keys.get(name, name)), 'requirement')}")
        if kind == "host":
            fn = node.get("fn")
            if not isinstance(fn, str) or not all(IDENT_RE.match(p) for p in fn.split(".")):
                raise EmitError(f"invalid host builtin: {fn!r}")
            _refuse_missing_host_root(fn)
            # item 130 §4.5: a provider-side `replay(…)` declaration. The
            # last-n form is lowered (the source holds that many items); the
            # durable cursor is refused by name rather than dropped, since a
            # declared cursor nothing can resume is exactly the vacuous
            # durability claim §4.5 keeps off the wire.
            count = _replay_count(node)
            if count is not None:
                return f"host.{fn}({{ replay: {count} }})"
            args = ", ".join(_expr(arg, ctx) for arg in node.get("args") or [])
            return f"host.{fn}({args})"
        # kind == "format"
        template = node.get("template")
        if not isinstance(template, str):
            raise EmitError(f"format template must be a string: {template!r}")
        args = [_expr(arg, ctx) for arg in node.get("args") or []]
        out = []
        pos = 0
        # v1/A4: split on placeholders and `$$` escapes first, then render
        for match in re.finditer(r"\$\$|\$(\d+)", template):
            out.append(_template_text(template[pos : match.start()]))
            if match.group(0) == "$$":
                out.append("$")
            else:
                index = int(match.group(1))
                if index >= len(args):
                    raise EmitError(
                        f"format placeholder ${index} out of range in {template!r}"
                    )
                out.append("${" + args[index] + "}")
            pos = match.end()
        out.append(_template_text(template[pos:]))
        return "`" + "".join(out) + "`"

    # ---- 2.0 dialect kinds ----
    if kind == "var":
        return _v3_var(node, ctx)

    if kind == "bin":
        return _binop(node, ctx)

    if kind == "un":
        operand = _expr(node.get("operand"), ctx)
        if node.get("op") == "!":
            return f"(!{operand})"
        if node.get("op") == "~":
            # Int32 bitwise complement (item 366): JS `~` returns a signed i32
            # `number`, so it needs no re-wrap and never traps.
            return f"(~{operand})"
        if node.get("op") == "-":
            if node.get("operands") == "Int":
                # BigInt negation is unbounded; re-impose the i64 bound so
                # negating Int.MIN traps like every other tier (arithmetic.md)
                return _bounded_i64(f"-{operand}", ctx)
            if node.get("operands") == "Int32":
                # `0 - Int32.MIN` overflows i32; re-impose the 32-bit bound.
                return f"revlI32(-{operand})"
            return f"(-{operand})"
        raise EmitError(f"unsupported unary operator {node.get('op')!r}")

    if kind == "field":
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        if node.get("sized_length"):
            # item 104 (cross-tier): property-form `.length` on a sized value in
            # a component position (the frontend keeps it a `field` node here and
            # marks it, since this emitter has no static type at the field site).
            # It is the code-point/element count, not a record member read — the
            # same `revlLen` the `len` node routes through (code points for a
            # `Str`, not UTF-16 units).
            return f"revlLen({target})"
        return _member(target, node.get("name"), "field")

    if kind == "index":
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        index_node = node["index"]
        # A `Map` subscript reads by KEY, whatever the key's type (issue #957):
        # the List path coerced it with `Number(...)`, so `m[k]` on a
        # `Map[Str, V]` emitted `revlIndex(m, Number(k))` — `NaN` for every key
        # that is not a decimal string, compiling cleanly and reading the wrong
        # entry. `revlMapIndex` faults on a miss, as every other tier now does.
        if node.get("key_type") is not None:
            return f"revlMapIndex({target}, {_expr(index_node, ctx)})"
        # A STRING-literal index is a property read on a dynamic/host value
        # (`tc["function"]`), not a List index — the checker only admits it on
        # an `Any`/host receiver, never on a `List`. Coercing it through
        # `Number(...)` (the List path) produced `tc[Number("function")]`
        # (`tc[NaN]`, always undefined). Emit the raw key straight (item 279).
        if isinstance(index_node, dict) and index_node.get("kind") == "lit" \
                and isinstance(index_node.get("value"), str):
            return f"{target}[{_string(index_node['value'])}]"
        # The index is an `Int` (bigint) and JS indexes with a `number`; TS
        # refuses a bigint index outright ("cannot be used as an index type").
        # A negative List index FAULTS on every tier (#549): `xs[-1]` reads
        # `undefined` in JS, so route the read through `revlIndex`, which throws
        # on a negative index the way go/rust/java panic and python raises.
        return f"revlIndex({target}, {_int_as_number(index_node, ctx)})"

    if kind == "len":
        # `xs.length` in field position (lower.py emits `len` rather than
        # `field` when the receiver is a sized type). revl types it `Int`. For
        # a `Str` the count is in code points, not UTF-16 units, so it routes
        # through `revlLen` (which leaves a List/Bytes receiver on `.length`).
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        return f"revlLen({target})"

    if kind == "builtin":
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        arg_nodes = list(node.get("args") or [])
        args = [_expr(a, ctx) for a in arg_nodes]
        return _ts_builtin(node.get("method"), target, args, arg_nodes, ctx,
                           node.get("recv"))

    if kind == "if":
        return (
            f"({_expr(node['cond'], ctx)} ? "
            f"{_expr(node['then'], ctx)} : {_expr(node['else'], ctx)})"
        )

    if kind == "arrow":
        # An arrow the checker typed carries its parameter types in the IR
        # (docs/function-types.md), and they are emitted verbatim — this is a
        # real TS signature, not an admission.
        #
        # An arrow with *no* expected type and no annotations is still on the
        # checker's unchecked frontier (typecheck.py header), and there the
        # parameter is written `any` deliberately: the compiler has no type,
        # and a guess would be worse than the admission. `strict` rejects only
        # an *implicit* any, so writing it is also what makes the file compile.
        names = node.get("params") or []
        declared = node.get("param_types") or []
        declared = list(declared) + [None] * (len(names) - len(declared))
        params = ", ".join(
            f"{_ident(p, 'arrow parameter')}: "
            f"{_ts_v3_type(t) if isinstance(t, str) and t not in ('Any', 'Never') else 'any'}"
            for p, t in zip(names, declared))
        # FR-1 (roadmap 77a): an arrow literal in a provide-method body binds
        # its parameters in the arrow's body scope. The emitted `((msgs2) =>
        # ...)` already binds the names, but the body renders against the
        # enclosing component scope, where the fallback renderer checks every
        # `name` against `scope.locals` and refused the parameter as unbound
        # (`msgs2` — the name the frontend fix (ddc5855) now binds). Mirror
        # `_v3_arm_body`: a child scope adds the params (`.add`, not `.bind` —
        # the lambda's parameters shadow in TS exactly as they shadow in revl,
        # so this is not the single-assignment rebinding). A pure 2.0 fn/test
        # body has no component scope and resolves names verbatim, so nothing
        # is bound there.
        # item 92: an arrow the checker typed against `(…) -> Async[T]` carries
        # `"async": true`. It renders `async (…) => …` and its body renders in
        # an async context (so an internal async-callable call is awaited).
        # Equally load-bearing: a *sync* arrow renders its body with
        # `in_async=False` — inheriting the enclosing `in_async` would let an
        # `await` land inside a non-async arrow, a tsc error.
        is_async = bool(node.get("async"))
        scope = ctx.component_scope
        if names and scope is not None:
            arrow_scope = scope.child()
            for p in names:
                arrow_scope.locals.add(_ident(p, "arrow parameter"))
            body_ctx = ctx.with_scope(arrow_scope, in_async=is_async, in_arrow=True,
                                      i64_tmp=False)
        else:
            body_ctx = ctx.with_scope(ctx.component_scope, in_async=is_async,
                                      in_arrow=True, i64_tmp=False)
        body = _expr(node["body"], body_ctx)
        # Mutable `var` captures are snapshotted by value at arrow-creation
        # time (docs/expressible-iteration.md Semantics), the py tier's
        # `lambda x, n=n: ...` (backends/python/emit.py). JS default
        # parameters cannot spell that — a parameter initializer's right-hand
        # side resolves to the parameter itself and hits the TDZ — so the
        # snapshot is an IIFE AROUND THE ARROW that shadows each capture with
        # its current value: `((n) => ((x) => (x + n)))(n)`, evaluated when
        # the arrow literal is created, exactly like a python default arg.
        # (Wrapping the arrow *body* instead would re-snapshot on every call
        # and observe the rebound `var` — a silent wrong answer.) An arrow
        # with no captures is emitted exactly as before.
        # item 435(b): the `async` here follows the declared type, not the
        # rendered body, so `(msgs) => model.complete(msgs)` emitted `async
        # (msgs: any) => (ctx.model.complete(msgs))`, a resolution hop over a
        # Promise the body already returns, measured at 2 excess microtask
        # turns and 2 excess Promise allocations per operation call
        # (`bench/codegen/typescript/cases/async_arrow.ts`). Drop the keyword
        # when the body renders no `await` AND the body IS that un-awaited
        # emission Promise: `async (p) => e` and `(p) => e` then have the same
        # TS type, `(p) => Promise<T>`, so the arrow stays assignable wherever
        # it was before. Any other body keeps `async`, because an arrow over a
        # plain value would otherwise return `T` where the callee's parameter
        # type says `Promise<T>`.
        if is_async and not _renders_await(body) \
                and _v3_emission_call_node(node.get("body"), body_ctx):
            is_async = False
        prefix = "async " if is_async else ""
        captures = node.get("captures") or []
        if captures:
            bound = [f"{_ident(c, 'capture')}: any" for c in captures]
            args = [_ident(c, "capture") for c in captures]
            return (f"(({', '.join(bound)}) => ({prefix}({params}) => ({body})))"
                    f"({', '.join(args)})")
        return f"({prefix}({params}) => ({body}))"

    if kind == "match":
        return _v3_match_expr(node, ctx)

    if kind == "do":
        return _v3_do_expr(node, ctx)

    if kind == "interp":
        parts = node.get("parts") or []
        segs = ["`"]
        for part_kind, value in parts:
            if part_kind == "text":
                segs.append(_template_text(value))
            else:  # ["expr", ir_node] — a full expression
                segs.append("${" + _expr(value, ctx) + "}")
        segs.append("`")
        return "".join(segs)

    if kind == "optfield":
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        return _member(target, node.get("name"), "optional field", optional=True)

    if kind == "optcall":
        # `?.m(..)`: the method is a STDLIB builtin (the checker types an
        # optcall through `builtin_check`, so there is no host-method row to
        # reach), and it must be rendered by the same table a plain `.m(..)`
        # goes through. Emitting `payload?.m(..)` instead put a method JS
        # values do not have on the receiver — `o?.length is not a function`,
        # `o?.to_int is not a function`, `o?.to_str is not a function`, and
        # eleven more — which the byte-agreement oracle emitted and no test
        # ever ran. (The python tier took the same step for the same reason;
        # backends/python/emit.py, `_RECV_VIA_OPT`.)
        #
        # The payload is bound by an arrow IIFE rather than a `const`, because
        # this is expression position. A NESTED chain inside an argument gets
        # its own arrow scope, so the inner binding shadows rather than
        # clobbers — the collision the python tier had to name its binder
        # around cannot arise here.
        target_node = node.get("target")
        target = _expr(target_node, ctx)
        if not (isinstance(target_node, dict) and target_node.get("kind") in _V3_ATOMIC_KINDS):
            target = f"({target})"
        arg_nodes = list(node.get("args") or [])
        args = [_expr(a, ctx) for a in arg_nodes]
        body = _ts_builtin(node.get("method"), _TS_OPT_BIND, args, arg_nodes,
                           ctx, _TS_RECV_VIA_OPT)
        return (f"(({_TS_OPT_BIND}: any) => {_TS_OPT_BIND} === undefined "
                f"? undefined : {body})({target})")

    if kind == "spawn":
        # instance-parametric components (docs/design-v2-instances.md): a spawn
        # is an acquisition that plugs the target component as a *child fiber* of
        # the spawner, each provided key isolated into its own fresh LOCAL realm
        # (an unlabelled `ctx.isolate`, a distinct identity per spawn — so two
        # instances never collide on a provision). `spawn(ctx, Worker, {config},
        # [realms])` returns a disposable handle; the step's `undo` disposes it,
        # tearing down that child fiber (its own nested teardown scope). The
        # target is a module-level plugin dict emitted like any component.
        target = node.get("component")
        if not isinstance(target, str) or not target.isidentifier():
            raise EmitError(f"bad spawn component {target!r}")
        cfg = "{" + ", ".join(
            f"{_string(k)}: {_expr(v, ctx)}"
            for k, v in (node.get("config") or {}).items()) + "}"
        realms = "[" + ", ".join(
            _string(r) for r in node.get("realms") or []) + "]"
        return f"spawn(ctx, {target}, {cfg}, {realms})"

    if kind == "instance-get":
        # instance-parametric components (docs/design-v2-instances.md): `s.<key>`
        # reads a provision back off a spawn handle. `target` is a
        # `SpawnHandle`, whose `.get(key)` resolves the key through the
        # instance's OWN private local realm — the realm the matching `spawn`
        # isolated it into (cordis' per-key `ctx.isolate`). Only the spawner
        # holding this handle reaches it: a sibling instance, isolated into a
        # different local realm, and the root cannot (supervision-tree
        # addressing). `service` is frozen inline on the node but needs no
        # emission here — cordis exposes the provision by key on the instance's
        # context, so the key alone resolves it (mirrors backends/python/emit.py
        # and the runtime `SpawnHandle.get`, backends/typescript/runtime.ts).
        target = _expr(node.get("target"), ctx)
        key = node.get("key")
        if not isinstance(key, str) or not key.isidentifier():
            raise EmitError(f"bad instance-get key {key!r}")
        return f"{target}.get({_string(key)})"

    if kind == "stream-merge":
        # item 130 Slice 3: the `merge(a, b)` fan-in behind `subscribe
        # merge(a, b)` — a derived stream owned by the subscription below it, so
        # `sub.close()` unwinds the whole chain off the ONE bracket the
        # `subscribe` registers (see `_stream_head`). Recursive, because a merged
        # stream is itself a stream.
        return _stream_head(node, ctx)
    if kind == "subscribe":
        # item 130 (roadmap #81): `subscribe <stream>` opens a single-consumer
        # subscription on the source and registers the bracket. The ts tier
        # takes the same async-generator shape as the py reference (design §4.6):
        # `host.Stream.subscribe` returns a `Subscription` whose `next()` awaits
        # an item raced against a cancel future and whose `close()` trips that
        # future synchronously — so the bracket inverse is reachable off the
        # teardown path even while a `next` is parked (the cancellation-first
        # fix, §9 Part A). `ctx` lets the subscription observe owner withdrawal.
        replay = _replay_count(node)
        stream = _stream_head(node.get("stream") or {}, ctx)
        policy = node.get("policy") or "error"
        # Slice 2: the derived combinator chain, the declared buffer capacity and
        # the `block`-policy drain window are each appended to an options object
        # only when DECLARED (a Slice 1 subscription emits the three-arg call).
        opts: list[str] = []
        stages = node.get("stages") or []
        if stages:
            rendered = []
            for stage in stages:
                name = stage.get("stage")
                if name == "take":
                    rendered.append(f'["take", {int(stage.get("count"))}]')
                else:
                    # a G6-pure arrow (rule 3.5) — a plain sync arrow
                    rendered.append(f'[{_string(name)}, {_expr(stage.get("fn"), ctx)}]')
            opts.append(f"stages: [{', '.join(rendered)}]")
        if node.get("buffer") is not None:
            opts.append(f"capacity: {int(node.get('buffer'))}")
        if node.get("drain") is not None:
            opts.append(f"drainMs: {int(node.get('drain'))}")
        if replay is not None:
            # §4.5: the last-n backlog this consumer asked for, delivered by the
            # runtime through the provider's own forward path before any live
            # item (the py reference's `replay={'count': n}`).
            opts.append(f"replay: {replay}")
        base = f"host.Stream.subscribe({stream}, {_string(policy)}, ctx"
        if opts:
            return f"{base}, {{ {', '.join(opts)} }})"
        return f"{base})"

    raise EmitError(f"unsupported expression kind {kind!r}")


def _replay_count(node: dict) -> Optional[int]:
    """The item-130 §4.5 last-n `replay(<n>)` a node carries, or None.

    ts mirrors the py reference for the whole reactive surface, and that now
    includes the last-n backlog: the provider holds the last n items in memory
    and a subscription that asks for k of them receives them through the
    provider's forward path before any live item. The py reference makes no
    recovery claim for that form either (its bracket is the ordinary
    closure-only one), so lowering it here agrees with the reference in full.

    The durable `replay(from: "<name>")` cursor is where the two tiers part.
    What makes it worth anything is §4.9: the cursor turns a crashed
    subscription from residue into a re-issuable descriptor, and that recovery
    surface is the WAL's, which lives on the py reference tier. A ts
    subscription that resumed an in-memory position and called it durable would
    be a claim nothing backs, so the cursor is refused by name rather than
    half-lowered, at the provider's declaration and at the consumer's request."""
    replay = node.get("replay")
    if not replay:
        return None
    if "cursor" in replay:
        raise EmitError(
            "a durable stream `replay(from: …)` cursor is not lowered on the "
            "cordis-ts tier; a durable cursor is what makes a crashed "
            "subscription reconstructible rather than residue, and that "
            "recovery surface is the py reference tier's WAL (item 130 §4.5, "
            "§4.9). The last-n `replay(<n>)` form does lower here; try "
            "`--backend py` for the cursor")
    return int(replay["count"])


def _statement(rendered: str) -> str:
    """An expression rendered as a statement line. An awaited call renders as
    `(await f(x))` so it stays atomic inside a larger expression, but a line
    that STARTS with `(` continues the previous line under ASI (`const a = g()`
    then `(await f(a))` parses as `g()(await f(a))`), so the statement form
    drops the parentheses (issue #1369, an async method's `emit` statement)."""
    if rendered.startswith("(await ") and rendered.endswith(")") \
            and _balanced(rendered[1:-1]):
        return rendered[1:-1]
    return rendered


def _asi_safe(rendered: str) -> str:
    """An expression statement that cannot glue onto the line before it.

    JS ASI does not end a statement before a line that starts with `(`, `[`
    or a backtick, so `$revl_frame.journalBegin()` followed by a parenthesized
    acquisition (`((!revlEq(x, undefined)) ? m.remove(k) : noop())`, a ternary
    effect) parses as `journalBegin()(...)` and throws "is not a function" when
    the bracket runs (issue #2501). The same holds for every bare expression
    statement the emitter writes (a fn-body expression statement, a sync
    `emit`, a timer firing), so each of them goes through here. A leading `;`
    ends the previous statement.

    A line that starts with `{` is the other way round: ASI is not the problem,
    the parser is. TypeScript reads `{a: 1n, b: 2n}` at statement position as
    a block (with a labelled statement inside it) and the file does not
    compile ("Expected a semicolon or an implicit semicolon after a
    statement", issue #2508, a fn-body statement that is only a record
    literal). A `;` cannot help; the record is wrapped, `;({a: 1n, b: 2n})`,
    which makes it the object literal it is and keeps the ASI guard. Every
    other line is returned unchanged.

    `+`, `-` and `/` are the other ASI hazards, and no rendered expression can
    start with one: the lexer has no signed or regex literal, revl has no
    unary `+`, and `_expr`'s `un` arm spells `-` as `revlI64(-x)` (Int),
    `revlI32(-x)` (Int32) or `(-x)` (Float), so a negation leads with a name
    or `(`, and every `bin` leads with `(` or a `revl*` helper name."""
    if rendered[:1] == "{":
        return ";(" + rendered + ")"
    if rendered[:1] in ("(", "[", "`"):
        return ";" + rendered
    return rendered


def _balanced(text: str) -> bool:
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _method_body(steps: list, ctx: "_Ctx", indent: str,
                 method_is_async: bool = False, frame_var: Optional[str] = None,
                 provide_name: Optional[str] = None,
                 method_name: Optional[str] = None) -> list[str]:
    """Steps inside a provide-method body.

    These run while the component is ACTIVE; `effect` steps go through
    `ctx.effect` so their undos join the component fiber's accumulator. An
    `async` service operation (services 2.0 §5) lowers to an `async` method,
    whose body may `await` a host async value or an instance disposal (A1);
    a `sync` method rejects `await`, matching the reference tier.

    item 318: a WITNESSED effect in a method body is the per-tool-call H1 seam —
    it does NOT go through `ctx.effect` (unsound: disposed before the body's
    `drain`), but registers into the component's activation `Frame` directly via
    `_method_witnessed_step`. `frame_var` is that frame (always present when a
    method body has a witnessed effect, because `_needs_frame` forces it).
    """
    scope = ctx.component_scope
    lines: list[str] = []
    # issue #273: a method body has no declared local types either; the same
    # pre-pass types its `[]` bindings (there is no `returns` to lean on here,
    # so it decides from the pushes, or falls back to `any[]`).
    empty_lists = _v3_empty_list_types(steps, None, None)
    for step in steps:
        kind = step.get("step")
        if kind == "let":
            name = scope.bind(step["name"])
            keyword = "let" if step.get("mutable") else "const"
            # issue #273: `[]` alone has no element type; annotate it.
            ann = ""
            if _v3_is_empty_list(step.get("value")):
                ann = ": " + empty_lists.get(step.get("name"), "any[]")
            lines.append(
                f"{indent}{keyword} {name}{ann} = {_expr(step['value'], ctx)}")
        elif kind == "assign":
            lines.append(f"{indent}{_ident(step['name'], 'binding')} = "
                         f"{_expr(step['value'], ctx)}")
        elif kind == "return":
            # a void service operation returns nothing at all
            if step.get("expr") is None:
                lines.append(f"{indent}return")
            else:
                lines.append(f"{indent}return {_expr(step['expr'], ctx)}")
        elif kind in ("effect", "let-effect") \
                and _witnessed_extern(step.get("acquire"), ctx) is not None:
            # item 318: a per-tool-call witnessed fs mutation. Registered into
            # the component activation frame (parked for `drain`), NOT adopted as
            # a sibling `ctx.effect` — see `_method_witnessed_step` /
            # `Frame.transactionalMethod`.
            wit = _witnessed_extern(step.get("acquire"), ctx)
            ctx._counter[0] += 1
            site = f"{provide_name or 'provide'}.{method_name or 'method'}#{ctx._counter[0]}"
            bind = None
            if kind == "let-effect":
                bind = scope.bind(step["bind"])
            _method_witnessed_step(step, wit, ctx, indent, lines, frame_var, bind, site)
        elif kind in ("effect", "let-effect"):
            bind = None
            if kind == "let-effect":
                bind = scope.bind(step["bind"])
                lines.append(f"{indent}let {bind}: any")
            acquire = _expr(step["acquire"], ctx)
            undo = _expr(step["undo"], ctx)
            lines.append(f"{indent}ctx.effect(() => {{")
            # issue #2009: arm the host-map write journal immediately before the
            # bracket's forward write — the method-body analog of py's
            # `_revl_frame._journal_begin()` at backends/python/emit.py:3103.
            # The journal closes where the bracket's inverse is registered
            # (`Frame.guard` below), exactly as py closes it at the yield site
            # (`Frame._guard` -> `_take_journal`, runtime.py:3690/3630).
            if frame_var is not None:
                lines.append(f"{indent}  {frame_var}.journalBegin()")
            if bind is not None:
                lines.append(f"{indent}  {bind} = {acquire}")
            else:
                lines.append(f"{indent}  {_asi_safe(acquire)}")
            inverse = _pinned_arrow(step, "undo", f"() => {undo}")
            # issue #2009: the inverse runs with the journal re-armed, so a key
            # only the undo writes is judged too (py `Frame._guard`, 3690).
            if frame_var is not None:
                inverse = f"{frame_var}.guard({inverse})"
            if bind is not None and _is_map_cas(step.get("acquire")):
                # item 397: result-guarded undo. A `false` CAS registers the
                # identity inverse (a no-op disposer), so teardown never removes
                # the winning claimant's entry.
                lines.append(f"{indent}  return {bind} ? {inverse} : () => {{}}")
            else:
                lines.append(f"{indent}  return {inverse}")
            lines.append(f"{indent}}})")
        elif kind == "emit":
            # item 247 (method-body compensate remainder): a method-body
            # compensation is a first-class COMPENSATION on the component's
            # activation frame (the method-body analog of item 247's
            # activation-body site), NOT a bare `ctx.effect(() => { ...; return
            # () => <offset> })` bracket. A bare bracket is disposed by cordis
            # BEFORE the body `drain`, so it fires the offset on a CLEAN unload
            # (destroying the deliverable), interleaves with proof inverses, and
            # is unguarded. `frame.compensationMethod` makes it abort-only:
            # discharged on a commit, drained in Phase 2 after every proof
            # inverse, guarded and residue-collected. Fire the emission first,
            # then register one compensation per crossing: the site-spelled
            # clause, else the extern's own declared one (item 254, issues
            # #1592 and #1902).
            lines.append(f"{indent}{_asi_safe(_statement(_expr(step['expr'], _emit_ctx(step, ctx))))}")
            for comp_node in _emit_compensations(step, ctx):
                _register_compensation(
                    comp_node, ctx, lines, indent, frame_var,
                    f"{provide_name or 'provide'}.{method_name or 'method'}",
                    provide_name or "provide",
                    f"{frame_var}.compensationMethod")
        elif kind == "await":
            # A1: legal only in an `async` provide-method (services 2.0 §5); a
            # sync method has no in-flight window. The await lands, then control
            # returns to the caller — used here so a request can `await
            # handle.dispose()` and see an instance reclaimed synchronously.
            if not method_is_async:
                raise EmitError(
                    "await steps are not allowed inside sync provide-method bodies (A1)")
            lines.append(f"{indent}await {_expr(step['expr'], ctx)}")
        elif kind == "if":
            # issue #548: control flow over the method's value computation. The
            # arms are pure (registration refused at lowering) and their inner
            # steps are ordinary method steps, so they recurse through this same
            # renderer — byte-for-byte the fn-grammar `_v3_stmt` shape.
            lines.append(f"{indent}if ({_expr(step['cond'], ctx)}) {{")
            lines.extend(_method_body(step.get("then") or [], ctx, indent + "  ",
                                      method_is_async, frame_var, provide_name,
                                      method_name))
            if step.get("else"):
                lines.append(f"{indent}}} else {{")
                lines.extend(_method_body(step["else"], ctx, indent + "  ",
                                          method_is_async, frame_var,
                                          provide_name, method_name))
            lines.append(f"{indent}}}")
        elif kind == "while":
            lines.append(f"{indent}while ({_expr(step['cond'], ctx)}) {{")
            lines.extend(_method_body(step.get("body") or [], ctx, indent + "  ",
                                      method_is_async, frame_var, provide_name,
                                      method_name))
            lines.append(f"{indent}}}")
        elif kind == "for":
            bind = scope.bind(step["bind"])
            lines.append(
                f"{indent}for (const {bind} of {_expr(step['iterable'], ctx)}) {{")
            lines.extend(_method_body(step.get("body") or [], ctx, indent + "  ",
                                      method_is_async, frame_var, provide_name,
                                      method_name))
            lines.append(f"{indent}}}")
        elif kind == "break":
            lines.append(f"{indent}break")
        elif kind == "continue":
            lines.append(f"{indent}continue")
        elif kind == "provide":
            raise EmitError("provide steps are not allowed inside method bodies")
        else:
            raise EmitError(f"unknown step in method body: {kind!r}")
    return lines


def _provide_impl(step: dict, ctx: "_Ctx", services: dict, indent: str,
                  frame_var: Optional[str] = None,
                  component_name: Optional[str] = None) -> list[str]:
    scope = ctx.component_scope
    service_name = step.get("service")
    service = services.get(service_name)
    if service is None:
        raise EmitError(f"provide references unknown service {service_name!r}")
    declared = service.get("methods") or {}

    lines: list[str] = []
    for method in step.get("methods") or []:
        name = _method_ident(method.get("name"))
        if name not in declared:
            raise EmitError(
                f"method {name!r} is not declared by service {service_name!r}"
            )
        params = [ _ident(p, "parameter") for p in method.get("params") or [] ]
        spec_params = declared[name].get("params") or []
        # v1/A6: method params are the surface names binding the body; the
        # *types* come from the service declaration (arity must agree)
        if len(params) != len(spec_params):
            raise EmitError(
                f"method {name!r} arity does not match service {service_name!r}"
            )
        body_scope = scope.child()
        for param in params:
            body_scope.locals.add(param)
        # The implementation's param types must line up with the service
        # interface's (the object is `satisfies <Service>`), so both resolve
        # names against the same declared-type set — the document's `types`,
        # carried on the rendering context. In a v1/v2 document that set is
        # empty, so an undeclared name (`Row`) erases to `unknown` on both sides.
        known_types = frozenset(ctx.types)
        sig = ", ".join(
            f"{p}: {_ts_type(spec.get('type'), known_types)}"
            for p, spec in zip(params, spec_params)
        )
        # services 2.0 §5: an async operation lowers to an async method, whose
        # body may await (A1). The flag lives on the service declaration, the
        # single source of truth for the operation's shape.
        method_is_async = bool(declared[name].get("async"))
        prefix = "async " if method_is_async else ""
        lines.append(f"{indent}{prefix}{name}({sig}) {{")
        # item 421 F6: a parameter the service declared `Secret[T]` is a declared
        # DISCLOSURE RECEIVER. `taint.py` strips the qualifier before lowering, so
        # `params[i]["secret"]` is the only surviving record that this position is
        # confidential — the same stamp backends/python/emit.py reads. Registering
        # the value at the head of the receiver is what lets `runtime.record`
        # scrub it out of the host trace when the body goes on to use it as a
        # `Map` key, a `pool.query` sql or a stream item. Emitted ONLY for a
        # method that actually declares one, so every other module is
        # byte-identical.
        secret_params = [
            param for param, spec in zip(params, spec_params)
            if isinstance(spec, dict) and spec.get("secret")
        ]
        if secret_params:
            lines.append(
                f"{indent}  host.markSecret({', '.join(secret_params)})")
        method_ctx = ctx.with_scope(body_scope, in_async=method_is_async)
        if frame_var is not None:
            method_ctx = method_ctx.with_compensation_frame(
                frame_var, f"{service_name}.{name}")
        # issue #1369: a method that crosses a computer-use verb is a UI
        # transaction unit; one that only reaches such an extern runs in a call
        # scope. Either way the body runs inside it, and a unit's failed call
        # settles what it registered (`Frame.uiTransaction`), as py does.
        scope_kind = ctx.ui_scopes.get(
            (component_name, step.get("name"), method.get("name")))
        body_indent = indent + "  "
        if scope_kind is not None and frame_var is not None:
            unit = _string(f"{step.get('name')}.{method.get('name')}")
            if scope_kind == "ui_transaction":
                opener = (f"return await {frame_var}.uiTransactionAsync({unit}, async () => {{"
                          if method_is_async else
                          f"return {frame_var}.uiTransaction({unit}, () => {{")
            else:
                opener = (f"return await {frame_var}.callScopeAsync({unit}, async () => {{"
                          if method_is_async else
                          f"return {frame_var}.callScope({unit}, () => {{")
            lines.append(f"{indent}  {opener}")
            body_indent = indent + "    "
        lines.extend(_method_body(method.get("body") or [],
                                  method_ctx,
                                  body_indent, method_is_async,
                                  frame_var, provide_name=service_name,
                                  method_name=name))
        if body_indent != indent + "  ":
            lines.append(f"{indent}  }})")
        lines.append(f"{indent}}},")
    return lines


# ---------------------------------------------------------------------------
# item 243 Slice 2b: the witnessed/compensation teardown loop
# (docs/design/teardown-contract.md, docs/design/243-witnessed-externs.md).
#
# Every activation-body step whose disposer joins the Frame's LIFO stack
# needs a `Crossing` (key/method/args/site) for its residue records. The
# crossing's `args` must be captured ONCE, at registration — never re-read at
# teardown (the contract's "no data hazard" reason for the phase split) — so
# a recognised call shape (component `target.method(args)`, a plain `fn`
# call, or a `host` builtin call) has each arg bound to a temp BEFORE the
# real call runs, and the real call is rebuilt from those same temps: no
# double evaluation, and the temps are `const`, so a later `assign` step
# elsewhere in the body cannot retroactively change what a deferred
# compensation closure sees.


def _crossing_key_name(target: Any) -> str:
    """A plain, compile-time STRING name for a call target — `Crossing.key`
    is typed `string` (a capability/service key an operator reads), never the
    runtime value itself. Covers every target shape `_expr` renders a local
    /requirement reference from; falls back to `'?'` for anything else rather
    than raising (a crossing's key is diagnostic, not load-bearing)."""
    if isinstance(target, dict):
        if target.get("kind") == "req":
            return target.get("name") or "?"
        if target.get("kind") == "name":
            return target.get("id") or "?"
        if target.get("kind") == "var":
            return target.get("name") or "?"
    return "?"


def _bind_call_temps(node: dict, ctx: "_Ctx", out: list[str], indent: str,
                     tmp_prefix: str) -> tuple[Optional[str], str, str, list[str]] | None:
    """Bind a recognised call's target + args to temps (registration-time
    capture) and return `(target_ts, key_str, method, temp_names)`, or `None`
    for an unrecognised shape. `target_ts` is the renderable TS expression the
    replayed call is invoked on (`None` for a bare `fn`/`host` call, which has
    no separate target); `key_str` is always a plain string, for
    `Crossing.key`. `out`/`indent` receive the `const` binding lines."""
    if not isinstance(node, dict):
        return None
    if "target" in node and "method" in node:
        target = node.get("target")
        target_tmp = f"{tmp_prefix}_key"
        out.append(f"{indent}const {target_tmp} = {_expr(target, ctx)}")
        temps = []
        for i, arg in enumerate(node.get("args") or []):
            tmp = f"{tmp_prefix}_arg{i}"
            out.append(f"{indent}const {tmp} = {_expr(arg, ctx)}")
            temps.append(tmp)
        return (target_tmp, _crossing_key_name(target), node.get("method"), temps)
    if node.get("kind") in ("fn", "host"):
        name = node.get("name") if node.get("kind") == "fn" else (node.get("fn") or "")
        temps = []
        for i, arg in enumerate(node.get("args") or []):
            tmp = f"{tmp_prefix}_arg{i}"
            out.append(f"{indent}const {tmp} = {_expr(arg, ctx)}")
            temps.append(tmp)
        return (None, name, name, temps)
    return None


def _call_method_name(node: Any) -> str:
    """Best-effort callee name for a residue record's `attempted.call` /
    `Frame.bracket`'s `undoMethod`, from any of the call shapes this document
    uses. Never raises — falls back to a generic label for anything else.

    An extern's declared `undo`/`compensate` slot is lowered by
    `src/revl/lower.py`'s `_lower_extern_expr` (-> `_lower_pure_expr`), which
    always produces the v3-dialect `{"kind": "call", "callee": {"kind":
    "var", "name": ...}, "args": [...]}` shape — even inside a v1-`ir_version`
    document, since an extern's own body is lowered independently of the
    document dialect its callers use. A component-site `undo`/`compensate`
    (a plain body step) instead uses whichever call shape that document's own
    steps use (`target`/`method`, `fn`, or `host`)."""
    if not isinstance(node, dict):
        return "undo"
    if "method" in node:
        return node.get("method") or "undo"
    if node.get("kind") == "fn":
        return node.get("name") or "undo"
    if node.get("kind") == "host":
        return node.get("fn") or "undo"
    if node.get("kind") == "call":
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            return callee.get("name") or "undo"
    return "undo"


def _acquire_method_name(node: Any) -> str:
    """The name of the ACQUISITION half of a bracket crossing.

    Separate from `_call_method_name` because that function also serves the
    `undo` slot, where `"undo"` is the right fallback. Here it is not: a
    residue record exists to name the crossing an operator must check by hand,
    and `Frame.referentOf` renders `method` as `<key>.<method>()`, so a
    fabricated name sends them looking for a method that does not exist.

    A `spawn` acquisition carries no `method`/`name`/`fn`, so it reached the
    generic fallback and a spawn crossing rendered as `w1.undo()`. It is named
    for the `spawn(ctx, Worker, ...)` call that actually performs it. Every
    other acquisition shape in the corpus (`fn`, `host`, `call`) resolves in
    `_call_method_name` already."""
    if isinstance(node, dict) and node.get("kind") == "spawn":
        return "spawn"
    return _call_method_name(node)


def _replay_call(node: dict, target_ts: Optional[str], method: str, temps: list[str]) -> str:
    """Rebuild the call expression from the temps `_bind_call_temps` bound,
    so the deferred (Phase-2 / undo) invocation never re-reads the original
    argument expressions."""
    args = ", ".join(temps)
    if "target" in node and "method" in node:
        return f"{target_ts}.{_method_ident(method)}({args})"
    if node.get("kind") == "fn":
        return f"{_ident(method, 'name')}({args})"
    if node.get("kind") == "host":
        return f"host.{method}({args})"
    raise EmitError(f"unreachable: _replay_call on unrecognised node {node!r}")


def _crossing_literal(key_str: str, method: str, arg_temps: list[str], site: str) -> str:
    args = ", ".join(arg_temps)
    return (f"{{ key: {_string(key_str)}, method: {_string(method or '?')}, "
           f"args: [{args}], site: {_string(site)} }}")


def _bracket_yield(frame_var: Optional[str], key: str, method: str, site: str,
                   undo_method: str, arrow: str) -> str:
    """One bracket disposer, routed through `Frame.bracket` so a Phase-1 raise
    is CAUGHT and RECORDED (`bracket-fault`) instead of breaking cordis'
    sequential disposal chain and starving every earlier-registered
    (later-disposed) inverse — docs/design/teardown-contract.md, "A failed
    inverse never skips the remaining Phase-1 inverses".

    runtime.ts's own Frame doc states the Phase-1 guarantee holds only
    "PROVIDED each disposer catches its own failure"; a bare `yield () =>
    <undo>` does not, so an EMITTED program had the hole even though the
    hand-built `Frame.bracket` API was already correct and unit-tested. The
    guard cannot sit in the runtime on this tier the way it does on py: the
    one value every disposer passes through also carries `ctx.provide`'s
    cordis effect object, whose identity the unwind branches on.

    The crossing's `args` stay empty on purpose — a bracket's acquisition
    arguments are not bound to temps (binding them would move every
    acquisition's emitted shape), and the record's job here is to NAME the
    inverse that faulted, which `key`/`method`/`undoMethod` already do.

    `frame_var` is `None` only where this component has no accumulator; the
    bare arrow is kept there, unchanged."""
    if frame_var is None:
        return f"yield {arrow}"
    crossing = _crossing_literal(key, method, [], site)
    return f"yield {frame_var}.bracket({crossing}, {_string(undo_method)}, {arrow})"


def _witnessed_extern(acquire: Any, ctx: "_Ctx") -> Optional[dict]:
    """The witnessed extern descriptor a step's acquisition calls, or `None`
    (mirrors backends/python/emit.py `_ComponentEmitter._witnessed_extern`).
    A witnessed effect is spelled as an effect-position call to a `witnessed`
    extern; lower.py emits that as a plain `fn`-kind acquisition node with no
    `undo` key (`_lower_effect_step`), so matching the callee name against the
    witnessed table is how a call site is told apart from an ordinary bracket."""
    if not ctx.witnessed or not isinstance(acquire, dict):
        return None
    if acquire.get("kind") != "fn":
        return None
    return ctx.witnessed.get(acquire.get("name"))


def _compensated_extern(expr: Any, ctx: "_Ctx") -> Optional[dict]:
    """The emission extern an `emit`'s expression calls when that extern
    DECLARES its own `compensate` (item 254), or `None`. Mirrors
    backends/python/emit.py `_ComponentEmitter._compensated_extern`: the call is
    a `fn`-kind node naming the extern."""
    if not ctx.compensated or not isinstance(expr, dict):
        return None
    if expr.get("kind") != "fn":
        return None
    return ctx.compensated.get(expr.get("name"))


def _emit_compensations(step: dict, ctx: "_Ctx") -> list:
    """The compensation an `emit` step registers: one per crossing (issue
    #1902). A site-spelled `compensate` clause REPLACES the extern's own
    declared one; the declared one is the default only when the site spells
    none. The rule the py reference and `fault._owed_compensations` keep."""
    if step.get("compensate") is not None:
        return [step["compensate"]]
    ext = _compensated_extern(step.get("expr"), ctx)
    if ext is not None:
        if ctx.comp_frame is not None and ext.get("name") in ctx.ui_externs:
            # issue #1369: in a provide method the computer-use extern's
            # `uiCrossing` wrapper registers it, so the statement does not
            return []
        return [_as_fn_call(ext["compensate"])]
    return []


def _as_fn_call(node: Any) -> Any:
    """An extern's declared slot is lowered in the pure-expression dialect
    (`{"kind": "call", "callee": {"kind": "var", ...}}`, see
    `_call_method_name`). Re-spell a bare named call as the component-site
    `fn` node, so `_bind_call_temps` binds its arguments at registration and
    the Phase-2 closure replays the call. Anything else is returned as is."""
    if isinstance(node, dict) and node.get("kind") == "call" and "target" not in node:
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            return {"kind": "fn", "name": callee.get("name"),
                    "args": list(node.get("args") or [])}
    return node


def _register_compensation(comp_node: Any, ctx: "_Ctx", lines: list[str],
                           indent: str, frame_var: str, site: str,
                           fallback_key: str, prefix: str) -> None:
    """Render one compensation registration after its emission fired.

    `prefix` is the registration call: `yield <frame>.compensation` on an
    activation body (the generator's LIFO) or `<frame>.compensationMethod` where
    there is no generator to yield into (a provide-method body, a timer firing).
    Args are bound to temps HERE, at registration, per the contract's "no data
    hazard": a deferred Phase-2 closure never re-reads a variable that a later
    step in the same body might have reassigned."""
    ctx._counter[0] += 1
    n = ctx._counter[0]
    site = f"{site}#{n}"
    bound_call = _bind_call_temps(comp_node, ctx, lines, indent, f"$revl_comp{n}")
    if bound_call is not None:
        target_ts, key_str, method, temps = bound_call
        run_ts = _replay_call(comp_node, target_ts, method, temps)
        crossing = _crossing_literal(key_str, method, temps, site)
        args_list = f"[{', '.join(temps)}]"
    else:
        # unrecognised compensate shape: eagerly snapshot its value now
        # (registration time) rather than close over a live binding. See this
        # module's doc on the fallback's documented limitation for a non-call
        # compensate expression.
        snap = f"$revl_comp{n}"
        lines.append(f"{indent}const {snap} = {_expr(comp_node, ctx)}")
        run_ts = snap
        crossing = _crossing_literal(fallback_key, "compensate", [], site)
        args_list = "[]"
    lines.append(
        f"{indent}{prefix}({crossing}, "
        f"{_string(method if bound_call is not None else 'compensate')}, "
        f"{args_list}, () => {run_ts})"
    )


def _witnessed_step(step: dict, ext: dict, ctx: "_Ctx", indent: str,
                    lines: list[str], frame_var: str, bind: Optional[str],
                    site: str) -> None:
    """Emit a witnessed effect (item 243): run the mutation, and on `Ok`
    register the extern's DECLARED inverse into the Frame as a TRANSACTIONAL
    entry carrying the `Ok` witness. Mirrors
    backends/python/emit.py._witnessed_step's Ok-conditional registration;
    unlike a bracket (which always replays), this entry's disposer replays
    ONLY on abort and is discharged on a clean commit
    (`Frame.transactional`)."""
    ctx._counter[0] += 1
    n = ctx._counter[0]
    tmp = f"$revl_wit{n}"
    acquire = step["acquire"]
    bound = _bind_call_temps(acquire, ctx, lines, indent, f"{tmp}_acq")
    if bound is None:  # pragma: no cover — lower.py always emits a `fn` node here
        raise EmitError(f"witnessed acquisition has an unrecognised shape: {acquire!r}")
    target_ts, key_str, method, temps = bound
    call_ts = _replay_call(acquire, target_ts, method, temps)
    crossing = _crossing_literal(key_str, method, temps, site)
    lines.append(f"{indent}const {tmp} = {call_ts}")
    lines.append(f"{indent}if ({tmp}.kind === 'Ok') {{")
    undo_node = ext["undo"]
    # 243's Slice-1-as-implemented note 1: `undo` reuses the acquire slot and
    # binds `result` to the `Ok` payload. `result` is a synthetic arrow
    # parameter this codegen introduces, not an IR `let` binding, so it must
    # be declared on a CHILD scope (mirrors `_method_body`'s per-parameter
    # `scope.child()`) — rendering against the activation scope directly
    # would raise "reference to unbound name 'result'" (`_expr`'s `name`
    # branch checks `scope.locals`).
    undo_method = _call_method_name(undo_node)
    undo_scope = ctx.component_scope.child()
    undo_scope.locals.add("result")
    undo_ts = _expr(undo_node, ctx.with_scope(undo_scope))
    lines.append(
        f"{indent}  yield {frame_var}.transactional({crossing}, {_string(undo_method)}, "
        f"(result) => {undo_ts}, {tmp}.value)"
    )
    lines.append(f"{indent}}}")
    if bind is not None:
        lines.append(f"{indent}const {bind} = {tmp}")


def _method_witnessed_step(step: dict, ext: dict, ctx: "_Ctx", indent: str,
                           lines: list[str], frame_var: str, bind: Optional[str],
                           site: str) -> None:
    """Emit a witnessed effect inside a PROVIDE-METHOD body (item 318): the
    per-tool-call H1 seam. Run the mutation, and on `Ok` register the extern's
    DECLARED inverse into the ENCLOSING COMPONENT'S activation frame as a
    transactional entry carrying the `Ok` witness. Mirrors
    backends/python/emit.py._method_witnessed_step.

    The activation-body form (`_witnessed_step`) `yield`s the disposer into the
    body generator's own LIFO stack. A method body has no such generator, and
    adopting the entry as a sibling `ctx.effect` is unsound on this cordis-style
    tier (disposed BEFORE the body's `drain`, so a clean unload would observe
    `committed` still false and wrongly revert the deliverable — see
    `Frame.transactionalMethod`). So this calls the frame DIRECTLY:
    `frame.transactionalMethod(...)` parks the entry for `drain` to dispose once
    the commit-vs-abort bit is settled. On `Err` nothing is registered
    (Ok-conditional): a failed mutation touched nothing, so it schedules no
    rollback. `frame_var` is the component's activation `Frame`, in scope in
    every method body (the method closure captures the `apply`-local)."""
    ctx._counter[0] += 1
    n = ctx._counter[0]
    tmp = f"$revl_wit{n}"
    acquire = step["acquire"]
    bound = _bind_call_temps(acquire, ctx, lines, indent, f"{tmp}_acq")
    if bound is None:  # pragma: no cover — lower.py always emits a `fn` node here
        raise EmitError(f"witnessed acquisition has an unrecognised shape: {acquire!r}")
    target_ts, key_str, method, temps = bound
    call_ts = _replay_call(acquire, target_ts, method, temps)
    crossing = _crossing_literal(key_str, method, temps, site)
    lines.append(f"{indent}const {tmp} = {call_ts}")
    lines.append(f"{indent}if ({tmp}.kind === 'Ok') {{")
    undo_node = ext["undo"]
    # 243's Slice-1-as-implemented note 1: `undo` reuses the acquire slot and
    # binds `result` to the `Ok` payload — a synthetic arrow parameter this
    # codegen introduces, declared on a CHILD scope (mirrors `_witnessed_step`).
    undo_method = _call_method_name(undo_node)
    undo_scope = ctx.component_scope.child()
    undo_scope.locals.add("result")
    undo_ts = _expr(undo_node, ctx.with_scope(undo_scope))
    lines.append(
        f"{indent}  {frame_var}.transactionalMethod({crossing}, {_string(undo_method)}, "
        f"(result) => {undo_ts}, {tmp}.value)"
    )
    lines.append(f"{indent}}}")
    if bind is not None:
        lines.append(f"{indent}const {bind} = {tmp}")


def _method_body_needs_frame(steps: list, ctx: "_Ctx") -> bool:
    """True iff a provide-method body registers a witnessed (transactional)
    entry (item 318) OR a compensation (item 247 (method-body compensate remainder)) — the per-tool-call cases that
    need the component's activation `Frame`. A WITNESSED effect parks a
    transactional inverse (`transactionalMethod`); a method-body
    `emit ... compensate ...` parks a compensation (`compensationMethod`) — both
    must ride the frame's commit/abort discipline, NOT a bare `ctx.effect(...)`
    bracket (which cordis disposes before the body `drain`, firing the offset on
    a CLEAN unload — the item-247 soundness bug left on the method-body site).
    An ordinary method-body bracket still stays the pre-existing bare
    `ctx.effect(...)`, so the gate stays tight."""
    for step in steps or []:
        kind = step.get("step")
        if kind in ("let-effect", "effect") \
                and _witnessed_extern(step.get("acquire"), ctx) is not None:
            return True
        if kind == "emit" and _emit_compensations(step, ctx):
            return True
    # issue #3968: a started task is owned by the activation frame
    if _reaches_kind(steps, "start"):
        return True
    # issue #1511: a call to an extern that declares its own `compensate`, in
    # any position (a `let`, a `return`, an argument, an `if` arm, nested)
    return _reaches_declared(steps, ctx)


def _reaches_kind(node: Any, kind: str) -> bool:
    """Whether *node* (any IR subtree) holds an expression of `kind`."""
    if isinstance(node, dict):
        if node.get("kind") == kind:
            return True
        return any(_reaches_kind(value, kind) for value in node.values())
    if isinstance(node, list):
        return any(_reaches_kind(item, kind) for item in node)
    return False


def _reaches_declared(node: Any, ctx: "_Ctx") -> bool:
    """Whether *node* (any IR subtree) calls an extern that declares its own
    `compensate`."""
    if not ctx.compensated:
        return False
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in ctx.compensated:
            return True
        return any(_reaches_declared(value, ctx) for value in node.values())
    if isinstance(node, list):
        return any(_reaches_declared(item, ctx) for item in node)
    return False


def _emit_ctx(step: dict, ctx: "_Ctx") -> "_Ctx":
    """The view an `emit` statement renders its own call in. When that call is
    to an extern declaring a `compensate`, the statement registers it
    (`_emit_compensations`), so `_declared_call` renders that one node bare
    rather than registering it a second time (issue #1511)."""
    expr = step.get("expr")
    if _compensated_extern(expr, ctx) is None:
        return ctx
    return ctx.with_declared_statement(expr)


def _needs_frame(component: dict, ctx: "_Ctx") -> bool:
    """True iff this component's activation body registers at least one
    transactional (witnessed) or compensation entry — the two entry kinds
    that actually need the `Frame` apparatus (item 243 Slice 2b).

    A plain bracket never needs `Frame` (it stays the pre-existing bare
    `yield () => <undo>`, matching backends/python/emit.py byte-for-byte —
    see `_component_step`'s comment), so a component using ONLY brackets, and
    a document with no such component at all, must emit with NO `Frame`
    construction and no `begin`/`drain` sentinels — byte-identical to before
    this slice. Walks `if` branches (the only nesting an activation-body step
    reaches in this document's `body` list) and a `timer` step's emissions: a
    timer body cannot spell `compensate` (the parser refuses it), but an
    emitted extern that declares its own registers it on every firing (issue
    #1592). A witnessed call is refused outside activation effect position, so
    a timer body never contributes one."""
    def walk(steps: list) -> bool:
        for step in steps or []:
            kind = step.get("step")
            if kind in ("let-effect", "effect") and _witnessed_extern(step.get("acquire"), ctx) is not None:
                return True
            if kind == "emit" and _emit_compensations(step, ctx):
                return True
            # a timer firing that emits an extern declaring its own
            # `compensate` registers it on the activation frame (issue #1592)
            if kind == "timer" and any(_emit_compensations(e, ctx)
                                       for e in step.get("body") or []):
                return True
            if kind == "if":
                if walk(step.get("then") or []) or walk(step.get("else") or []):
                    return True
            # item 318: a provide-method body that does a WITNESSED effect
            # (per-tool-call H1) registers into this activation frame, so the
            # component needs `Frame` even when its activation body alone would
            # not. Only witnessed method effects count (see
            # `_method_body_needs_frame`) — an ordinary method-body bracket does
            # not, keeping the gate tight.
            if kind == "provide":
                for method in step.get("methods") or []:
                    if _method_body_needs_frame(method.get("body") or [], ctx):
                        return True
                    # issue #1369: a call scope lives on the frame
                    if (component.get("name"), step.get("name"),
                            method.get("name")) in ctx.ui_scopes:
                        return True
        return False

    return walk(component.get("body") or [])


def _has_bracket(component: dict) -> bool:
    """True iff this component's activation body yields at least one BRACKET
    disposer (an ordinary `let-effect`/`effect` acquisition, or a `timer`'s
    cancel inverse).

    Such a component needs a `Frame` too — not for the `begin`/`drain`
    sentinels (`_needs_frame` still governs those, so teardown SEMANTICS are
    unchanged), but purely as the accumulator `Frame.bracket` records a
    Phase-1 `bracket-fault` into. Without one a raising inverse breaks cordis'
    sequential disposal chain and silently starves every earlier-registered
    entry (docs/design/teardown-contract.md; see `_bracket_yield`).

    A witnessed acquisition is NOT a bracket — it registers through
    `Frame.transactional`, which `_needs_frame` already covers."""
    def walk(steps: list) -> bool:
        for step in steps or []:
            kind = step.get("step")
            if kind in ("let-effect", "effect"):
                return True
            if kind == "timer":
                return True
            if kind == "if":
                if walk(step.get("then") or []) or walk(step.get("else") or []):
                    return True
            # issue #2009: a provide-method body's ordinary effect bracket is a
            # bare `ctx.effect` disposer, so it never reaches `Frame.bracket` —
            # but its `undo` IS handed to `Frame.guard`, which is what closes
            # the journal that bracket's `journalBegin` opened. That needs the
            # component's `Frame` to exist, exactly as an activation-body
            # bracket does, so the same gate must see it. A witnessed method
            # effect or a method-body compensation is not a bracket, but
            # `_needs_frame` already forces the Frame for both, so counting them
            # here would only be redundant.
            if kind == "provide":
                for method in step.get("methods") or []:
                    if _method_body_has_bracket(method.get("body") or []):
                        return True
        return False

    return walk(component.get("body") or [])


def _method_body_has_bracket(steps: list) -> bool:
    """True iff a provide-method body contains an ordinary `effect`/`let-effect`
    step, in any position (issue #2009; see `_has_bracket`)."""
    for step in steps or []:
        kind = step.get("step")
        if kind in ("let-effect", "effect"):
            return True
        if kind == "if":
            if (_method_body_has_bracket(step.get("then") or [])
                    or _method_body_has_bracket(step.get("else") or [])):
                return True
        if kind in ("while", "for") and _method_body_has_bracket(step.get("body") or []):
            return True
    return False


def _component_body(component: dict, services: dict, indent: str, doc_ctx: "_Ctx",
                    frame_var: Optional[str]) -> list[str]:
    """The activation body, lowered into one ctx.effect generator.

    item 259 slice 3: a run of `emit` steps the checker proved independent
    (`revl.parallel.parallel_plan_steps`, the partition py fans out) and that
    passes `_ts_group_eligible` fires concurrently (`_emit_parallel_group`);
    every other step renders exactly as before."""
    ctx = doc_ctx.with_scope(_Scope(component))
    lines: list[str] = []
    steps = component.get("body") or []
    plan = getattr(doc_ctx, "parallel_plan", None) or {}
    leaders = _ts_parallel_leaders(steps, plan.get(component.get("name")), ctx)
    i = 0
    while i < len(steps):
        step = steps[i]
        group = leaders.get(id(step))
        if group is not None:
            # a member with a compensation forces the Frame (`_needs_frame`),
            # so `frame_var` is set whenever the join registers one
            _emit_parallel_group(group, component, ctx, indent, lines, frame_var)
            i += len(group)
        else:
            _component_step(step, component, services, ctx, indent, lines, frame_var)
            i += 1
    return lines


def _ts_parallel_step_groups(ir: dict) -> dict:
    """Per-component fan-out plan (item 259 slice 3), the SAME partition the py
    tier reads (`backends/python/emit.py::_parallel_step_groups`). Fail-soft:
    any failure degrades to `{}`, every group then emits sequentially."""
    try:
        from revl.parallel import parallel_plan_steps  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - frontend absent: degrade to sequential
        return {}
    try:
        return parallel_plan_steps(ir)
    except Exception:  # noqa: BLE001 - a plan failure must never break codegen
        return {}


def _ts_call_idempotent(expr: Any, ctx: "_Ctx", *, inverse: bool) -> bool:
    """Whether a req-target or host-extern call is declared `idempotent` (or,
    with `inverse`, `undo_idempotent`), read the way py's emitter reads it."""
    if not isinstance(expr, dict):
        return False
    flags = ("idempotent", "undo_idempotent") if inverse else ("idempotent",)
    target = expr.get("target")
    if expr.get("kind") == "call" and isinstance(target, dict) \
            and target.get("kind") == "req":
        scope = ctx.component_scope
        service = scope.requires.get(target.get("name")) if scope is not None else None
        svc = (ctx.services or {}).get(service) or {}
        spec = (svc.get("methods") or {}).get(expr.get("method")) or {}
        return any(spec.get(f) for f in flags)
    name = expr.get("name") if expr.get("kind") == "fn" else None
    if name is None and expr.get("kind") == "call" and "target" not in expr:
        callee = expr.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            name = callee.get("name")
    ext = (ctx.externs_by_name or {}).get(name) or {}
    return any(ext.get(f) for f in flags)


def _ts_group_eligible(step: dict, ctx: "_Ctx") -> bool:
    """py's `_group_eligible` on this tier: an awaited `emit`, a req-target or
    direct host-extern shape (its records produced on the awaiting task, never
    a spawn-handle call), idempotent forward delivery, every compensation it
    registers idempotent-or-absent, and no approval."""
    if step.get("step") != "emit" or not step.get("async"):
        return False
    if step.get("approval") is not None:
        return False
    expr = step.get("expr")
    if not isinstance(expr, dict):
        return False
    target = expr.get("target")
    is_req = expr.get("kind") == "call" and isinstance(target, dict) \
        and target.get("kind") == "req"
    if not (is_req or expr.get("kind") == "fn"):
        return False
    if not _ts_call_idempotent(expr, ctx, inverse=False):
        return False
    return all(_ts_call_idempotent(c, ctx, inverse=True)
               for c in _emit_compensations(step, ctx))


def _ts_parallel_leaders(body: list, plan_groups: Optional[list],
                         ctx: "_Ctx") -> dict:
    """`id(leader step) -> [member steps]` for the groups this body may fan
    out: more than one member, every member a physically contiguous top-level
    step of this body, every member `_ts_group_eligible`. Anything else stays
    sequential (py's `_build_parallel_leaders`)."""
    pos = {id(step): i for i, step in enumerate(body)}
    leaders: dict = {}
    for group in plan_groups or []:
        if len(group) < 2:
            continue
        positions = [pos.get(id(step)) for step in group]
        if any(p is None for p in positions):
            continue
        if positions != list(range(positions[0], positions[0] + len(positions))):
            continue
        if not all(_ts_group_eligible(step, ctx) for step in group):
            continue
        leaders[id(group[0])] = list(group)
    return leaders


def _emit_parallel_group(members: list, component: dict, ctx: "_Ctx",
                         indent: str, lines: list[str], frame_var: str) -> None:
    """Render a proved-independent run of `emit` steps as a concurrent
    fire-then-join (item 259 slice 3, design §4.2), py's
    `_emit_parallel_group`: fire every member under its own record sink, then
    in PLAN order flush each branch's records and register each SUCCESSFUL
    branch's compensation, then raise the first fault."""
    ctx._counter[0] += 1
    group = f"$revl_group{ctx._counter[0]}"
    actx = ctx.with_scope(ctx.component_scope, in_async=True)
    lines.append(f"{indent}const {group} = await revlParallel([")
    for member in members:
        fire = _expr(member["expr"], _emit_ctx(member, actx))
        lines.append(f"{indent}  async () => {fire},")
    lines.append(f"{indent}])")
    for pos, member in enumerate(members):
        lines.append(f"{indent}revlFlush({group}[{pos}].records)")
        comp_lines: list[str] = []
        for comp_node in _emit_compensations(member, ctx):
            _register_compensation(
                comp_node, ctx, comp_lines, indent + "  ", frame_var,
                f"{component['name']}.body", component["name"],
                f"yield {frame_var}.compensation")
        if comp_lines:
            lines.append(f"{indent}if ({group}[{pos}].ok) {{")
            lines.extend(comp_lines)
            lines.append(f"{indent}}}")
    lines.append(f"{indent}revlRaiseFirst({group})")


def _uses_parallel(ir: dict, doc_ctx: "_Ctx") -> bool:
    """Whether some component's activation body fans a group out (item 259
    slice 3), the condition for importing the fan-out helpers."""
    plan = getattr(doc_ctx, "parallel_plan", None) or {}
    if not plan:
        return False
    for component in ir.get("components") or []:
        groups = plan.get(component.get("name"))
        if not groups:
            continue
        ctx = doc_ctx.with_scope(_Scope(component))
        if _ts_parallel_leaders(component.get("body") or [], groups, ctx):
            return True
    return False


def _parallel_imports(ir: dict, doc_ctx: "_Ctx", names: list) -> list:
    """The runtime names a fanned-out module adds (item 259 slice 3): the
    fan-out helpers, and `record`, which a fanned-out extern's `@ts` body
    records through, when the frame import did not already bring it."""
    if not _uses_parallel(ir, doc_ctx):
        return []
    extra = ["revlParallel", "revlFlush", "revlRaiseFirst"]
    return extra if "record" in names else extra + ["record"]


def _ts_emission_is_async(expr: dict, ctx: "_Ctx") -> bool:
    """True if a timer-body emission returns a `Promise` on this tier (item 170).

    A timer body the frontend coloured `async` reaches an async op; each such
    emission spawns a tracked in-flight `Promise` rather than firing-and-
    forgetting an un-awaited one. This mirrors the await-seed condition in
    `_expr`'s component-`call` branch (a req-target async service op, or a call
    to an async extern / async-colored callable), and the py backend's
    `_py_reaches_coroutine` gate on `_timer`. A timer body is emissions-only
    (`emit …`), so the emission expression is a single call and this top-level
    check suffices."""
    if not isinstance(expr, dict) or expr.get("kind") != "call":
        return False
    if "target" in expr:
        target = expr.get("target")
        scope = ctx.component_scope
        if isinstance(target, dict) and target.get("kind") == "req" \
                and scope is not None:
            method = expr.get("method")
            return (scope.requires.get(target.get("name")), method) in ctx.async_ops
        return False
    callee = expr.get("callee")
    return isinstance(callee, dict) and callee.get("kind") == "var" \
        and (callee.get("name") in ctx.async_names
             or callee.get("name") in ctx.async_locals)


def _await_statement(expr: dict, ctx: "_Ctx") -> str:
    """Render `expr` as a KEYWORD-LED `await …` statement (item 131).

    The activation-body await positions that discard the awaited value — the
    `await` step, an `await emit`, and an unbound `effect await` — emit an
    expression statement. Rendered under an in_async view, the shared `_expr`
    seeds the `await` for whatever the position suspends on: a req-target async
    op (`ctx.w.heat()` -> `(await ctx.w.heat())`), an async extern, or an async-
    colored fn (the sources the await step widened to under item 131). The
    `await` is hoisted to the front so the statement never begins with `(`,
    which JS ASI would otherwise glue to a preceding `yield () => <undo>` arrow
    (a real merge — verified: it makes `await` land in a sync arrow, a syntax
    error). This is exactly the `await <call>` shape the plain await step has
    always emitted; a req-op await is therefore byte-identical to before."""
    actx = ctx.with_scope(ctx.component_scope, in_async=True)
    rendered = _expr(expr, actx)
    if rendered.startswith("(await ") and rendered.endswith(")"):
        return "await " + rendered[len("(await "):-1]
    return "await " + rendered


#: Host acquisitions that create a resource a `handoff` state vector carries,
#: the ts peers of py's `_Closable`: a `Map` (its entries ARE the state) and a
#: `Pool` (state `null`, its type pinned). Emitted with `track()` only inside a
#: component that declares a `handoff`, so every other program is unchanged.
_HANDOFF_RESOURCE_FNS = {"Map.new", "Pool.open"}


def _handoff_resource(component: dict, step: dict) -> Optional[str]:
    """The IR bind name of a bound `let-effect` acquisition that belongs to the
    component's declared `handoff` state vector (item 53), or None.

    Py's `_Closable` resources register themselves on the activating frame;
    this tier's resources are plain runtime objects, so the emitter tells the
    frame explicitly (`$revl_frame.track(<bind>)`), keeping the captured vector
    in acquisition order, the order the successor reproduces, which is what
    makes the positional restore sound."""
    if step.get("step") != "let-effect":
        return None
    handoff = component.get("handoff")
    if not isinstance(handoff, dict) or not handoff.get("key"):
        return None
    acquire = step.get("acquire")
    if not isinstance(acquire, dict) or acquire.get("kind") != "host":
        return None
    if acquire.get("fn") not in _HANDOFF_RESOURCE_FNS:
        return None
    bind = step.get("bind")
    return bind if isinstance(bind, str) else None


def _component_step(step: dict, component: dict, services: dict, ctx: "_Ctx",
                    indent: str, lines: list[str], frame_var: Optional[str]) -> None:
    """One step of the activation body, appended to `lines`.

    Recursive because `if` branches hold ordinary body steps. `frame_var` is
    the emitted `Frame` local this component's `apply` builds (item 243
    Slice 2b) — every disposer this step yields is registered through it, so
    the three entry kinds (bracket / transactional / compensation) share its
    one LIFO stack (docs/design/teardown-contract.md).
    """
    scope = ctx.component_scope
    provides = component.get("provides") or {}
    kind = step.get("step")
    if kind in ("let-effect", "effect"):
        bind = step.get("bind") if kind == "let-effect" else None
        wit = _witnessed_extern(step.get("acquire"), ctx)
        if wit is not None:
            ctx._counter[0] += 1
            site = f"{component['name']}.body#{ctx._counter[0]}"
            bound = bind
            if kind == "let-effect":
                # reserve the surface name now (single-assignment check),
                # even though `_witnessed_step` binds it from a temp below —
                # matches every other `let-effect` branch's ordering.
                bound = scope.bind(step["bind"])
            _witnessed_step(step, wit, ctx, indent, lines, frame_var, bound, site)
        else:
            # An ordinary bracket: UNCHANGED, byte-for-byte, from before this
            # slice — a bare `yield () => <undo>`, exactly mirroring
            # backends/python/emit.py's plain (non-witnessed) `let-effect`/
            # `effect` branch (`yield lambda: <undo>`, emit.py:934/944). It is
            # NOT routed through `Frame.bracket`: py's own reference keeps the
            # plain acquire as a bare disposer the Frame's accumulator never
            # sees (only a witnessed call registers through the Frame), so
            # matching that byte-for-byte is what keeps every non-witnessed,
            # non-compensating program's emission identical to before this
            # slice (`_needs_frame`, below, is what makes the whole `Frame`
            # apparatus itself conditional on the same basis).
            # item 131: an async-flagged acquisition awaits its landed result
            # (not the in-flight Promise), THEN registers the inverse — the
            # `yield () => undo` is the next action in the same generator step,
            # so registration is boundary-atomic with the acquisition (design §4
            # clause 1). The `undo` stays sync (rule 3 keeps teardown
            # suspension-free). A sync acquisition carries no flag and is
            # byte-identical to before.
            cas_bind: Optional[str] = None
            # issue #2009: arm the host-map write journal immediately before the
            # bracket's forward write — the emitter's analog of py's
            # `_revl_frame._journal_begin()` at backends/python/emit.py:2066
            # (let-effect) and :2096 (effect). Nothing is emitted to CLOSE it:
            # py closes the journal where the bracket yields its undo
            # (`Frame._guard` -> `_take_journal`, runtime.py:3690/3630), and on
            # this tier that yield site is `Frame.bracket` itself, which
            # `_bracket_yield` below emits.
            if frame_var is not None:
                lines.append(f"{indent}{frame_var}.journalBegin()")
            if step.get("async"):
                if kind == "let-effect":
                    bind_name = scope.bind(step["bind"])
                    cas_bind = bind_name
                    # `const c = await …` — a `const`-led statement is ASI-safe,
                    # so the awaited call keeps its `(await …)` shape here.
                    actx = ctx.with_scope(ctx.component_scope, in_async=True)
                    lines.append(f"{indent}const {bind_name} = {_expr(step['acquire'], actx)}")
                else:
                    lines.append(f"{indent}{_await_statement(step['acquire'], ctx)}")
            else:
                acquire = _expr(step["acquire"], ctx)
                if kind == "let-effect":
                    bind_name = scope.bind(step["bind"])
                    cas_bind = bind_name
                    lines.append(f"{indent}const {bind_name} = {acquire}")
                else:
                    lines.append(f"{indent}{_asi_safe(acquire)}")
            # item 53: a component that declares a `handoff` carries its
            # stateful resources on the activation frame, so a swap can capture
            # them from the live provider before teardown and seat them in the
            # successor (runtime.ts `swapProvider`). `tracked` is only non-None
            # for a bound let-effect of a resource, whose emitted local
            # `bind_name` the branches above just bound.
            tracked = _handoff_resource(component, step)
            if tracked is not None and frame_var is not None:
                lines.append(f"{indent}{frame_var}.track({bind_name})")
            undo = _expr(step["undo"], ctx)
            acquire_node = step.get("acquire") or {}
            b_key = step.get("bind") or _acquire_method_name(acquire_node)
            b_method = _acquire_method_name(acquire_node)
            b_site = f"{component['name']}.body:{b_key}"
            b_undo = _call_method_name(step.get("undo"))
            if cas_bind is not None and _is_map_cas(step.get("acquire")):
                # item 397: result-guarded undo. A `false` CAS registers the
                # identity inverse (a no-op disposer), so teardown never removes
                # the winning claimant's entry. Mirrors py's `yield lambda:
                # (<undo> if <bind> else None)`.
                arrow = f"{cas_bind} ? () => {undo} : () => {{}}"
            else:
                arrow = f"() => {undo}"
            lines.append(indent + _bracket_yield(
                frame_var, b_key, b_method, b_site, b_undo, arrow))
    elif kind == "emit":
        # item 131: `await emit …` awaits the boundary crossing so the emission
        # actually fires — a bare async emit would leave a floating, unordered
        # Promise. Emitted keyword-led (`await …`) so it never begins with `(`;
        # the compensation registers after, as in the sync spelling. A sync emit
        # carries no flag and is byte-identical to before.
        ectx = _emit_ctx(step, ctx)
        if step.get("async"):
            lines.append(f"{indent}{_await_statement(step['expr'], ectx)}")
        else:
            lines.append(f"{indent}{_asi_safe(_expr(step['expr'], ectx))}")
        # item 247: a compensation entry: audit-facing, best-effort,
        # ABORT-ONLY, Phase 2 (never on a clean unload). Both the site-spelled
        # clause and the extern's own declared one (item 254, issue #1592)
        # register here, in that order.
        for comp_node in _emit_compensations(step, ctx):
            _register_compensation(
                comp_node, ctx, lines, indent, frame_var,
                f"{component['name']}.body", component["name"],
                f"yield {frame_var}.compensation")
    elif kind == "await":
        # v1/A1: the await lands (inertia), then the yield closes the
        # iteration so a divert during the await skips every later step.
        # item 131 widens the await step's suspension sources from req-ops /
        # `Job.run` to also include an async extern or an async-colored fn;
        # `_await_statement` renders under an in_async view so those await too.
        # A req-op await stays byte-identical (`await ctx.w.heat()`).
        lines.append(f"{indent}{_await_statement(step['expr'], ctx)}")
        lines.append(f"{indent}yield () => {{}}  // iteration boundary (A1)")
    elif kind == "provide":
        name = step.get("name")
        if name not in provides:
            raise EmitError(
                f"provide step {name!r} is not declared in the component "
                f"header of {component.get('name')!r}"
            )
        if provides[name] != step.get("service"):
            raise EmitError(
                f"provide step {name!r} service does not match the header"
            )
        if name in CONTEXT_MEMBERS:
            raise EmitError(
                f"provision key {name!r} collides with a cordis Context "
                f"member — `ctx.{name}` already exists. Rename the key."
            )
        # R5: the withdrawal inverse is the runtime's own (ctx.provide is
        # revertible); yielding the wrapper slots it into this body
        # effect's LIFO sequence.
        lines.append(f"{indent}yield ctx.provide({_string(_host_key(name))}, {{")
        lines.extend(_provide_impl(step, ctx, services, indent + "  ", frame_var,
                                   component.get("name")))
        lines.append(f"{indent}}} satisfies {_ident(step['service'], 'service')})")
    elif kind == "if":
        # An activation guard (A8). Branches hold ordinary body steps, so a
        # `yield` inside one keeps its place in the accumulator's LIFO order —
        # being a generator body makes that work with no handling here.
        lines.append(f"{indent}if ({_expr(step['cond'], ctx)}) {{")
        for nested in step.get("then") or []:
            _component_step(nested, component, services, ctx, indent + "  ", lines, frame_var)
        if step.get("else"):
            lines.append(f"{indent}}} else {{")
            for nested in step["else"]:
                _component_step(nested, component, services, ctx, indent + "  ", lines, frame_var)
        lines.append(f"{indent}}}")
    elif kind == "fail":
        # A8: refusing activation is a throw out of the body. Whatever the
        # accumulator already holds is reverted by the runtime, so a partly
        # activated component still leaves no residue (R4).
        lines.append(f"{indent}throw new Error({_expr(step['message'], ctx)})")
    elif kind == "timer":
        # A timer (item 57): a revertible schedule. The firing closure holds
        # the body's emissions; `host.scheduleEvery`/`scheduleAfter` register it
        # with the clock coeffect and return a handle, and the yielded
        # `() => handle.cancel()` is the derived inverse — so unloading the
        # component cancels the timer through the same accumulator LIFO that
        # reverts every other effect (no orphaned interval; docs/time-coeffect.md).
        ctx._counter[0] += 1
        n = ctx._counter[0]
        fn = f"$revl_timer_{n}"
        handle = f"$revl_timer_{n}_h"
        verb = "scheduleEvery" if step.get("mode") == "every" else "scheduleAfter"
        emissions = step.get("body") or []
        for emission in emissions:
            if emission.get("step") != "emit":  # pragma: no cover — lowerer invariant
                raise EmitError(f"a timer body carries emissions only, "
                                f"found {emission.get('step')!r}")
        interval = int(step["interval_ms"])
        # an emitted extern that declares its own `compensate` registers it on
        # every firing, after the fire (item 254, issue #1592). A firing has no
        # generator to yield into, so it uses the provide-method form.
        timer_site = f"{component['name']}.timer{n}"
        if not step.get("async"):
            lines.append(f"{indent}const {fn} = () => {{")
            for emission in emissions:
                lines.append(f"{indent}  {_asi_safe(_expr(emission['expr'], _emit_ctx(emission, ctx)))}")
                for comp_node in _emit_compensations(emission, ctx):
                    _register_compensation(
                        comp_node, ctx, lines, indent + "  ", frame_var,
                        timer_site, component["name"],
                        f"{frame_var}.compensationMethod")
            lines.append(f"{indent}}}")
            lines.append(f"{indent}const {handle} = host.{verb}({interval}, {fn})")
            lines.append(indent + _bracket_yield(
                frame_var, handle, verb, f"{component['name']}.body:{handle}",
                "cancel", f"() => {handle}.cancel()"))
            return
        # async in-flight window (item 170): a timer body the frontend coloured
        # `async` reaches an async op, whose emission returns a `Promise`. Each
        # async emission is *spawned* as a tracked in-flight task (a per-timer
        # Set) rather than fired-and-forgotten un-awaited: the firing returns
        # immediately, and the harness's `_revl_settle` after a clock advance
        # drains the microtask-queued in-flight work to quiescence before the
        # next statement observes it (docs/time-coeffect.md §advance). The
        # inverse cancels the schedule AND drops every still-in-flight task, so a
        # torn-down timer leaves no orphaned in-flight reference (R4/A8) — the
        # sync path's residue-free teardown extended to the async case. (A JS
        # Promise is not abortable, so "drop in-flight" clears tracking rather
        # than aborting mid-flight the way py's `task.cancel()` does; the settle
        # before any assert has already drained the window, and a still-pending
        # body's effect lands in its own component's ledger, reverted there.) A
        # sync timer body carries no `async` key and emits byte-identically.
        inflight = f"$revl_timer_{n}_inflight"
        lines.append(f"{indent}const {inflight} = new Set<Promise<void>>()")
        lines.append(f"{indent}const {fn} = () => {{")
        for emission in emissions:
            expr = emission["expr"]
            rendered = _expr(expr, _emit_ctx(emission, ctx))
            if _ts_emission_is_async(expr, ctx):
                # spawn the suspension into the in-flight window and track it so
                # the inverse can drop it; a settled task removes itself.
                lines.append(f"{indent}  const _revl_task: Promise<void> = "
                             f"Promise.resolve({rendered})"
                             f".then(() => {{ {inflight}.delete(_revl_task) }}, "
                             f"() => {{ {inflight}.delete(_revl_task) }})")
                lines.append(f"{indent}  {inflight}.add(_revl_task)")
            else:
                # a sync emission in a mixed body still fires inline
                lines.append(f"{indent}  {_asi_safe(rendered)}")
                for comp_node in _emit_compensations(emission, ctx):
                    _register_compensation(
                        comp_node, ctx, lines, indent + "  ", frame_var,
                        timer_site, component["name"],
                        f"{frame_var}.compensationMethod")
        lines.append(f"{indent}}}")
        lines.append(f"{indent}const {handle} = host.{verb}({interval}, {fn})")
        lines.append(indent + _bracket_yield(
            frame_var, handle, verb, f"{component['name']}.body:{handle}",
            "cancel", f"() => {{ {handle}.cancel(); {inflight}.clear() }}"))
    elif kind == "stream-iter":
        _stream_iter(step, component, services, ctx, indent, lines, frame_var)
    elif kind == "return":
        raise EmitError("return steps are only allowed inside method bodies")
    else:
        raise EmitError(f"unknown step: {kind!r}")


def _stream_iter(step: dict, component: dict, services: dict, ctx: "_Ctx",
                 indent: str, lines: list[str], frame_var: Optional[str]) -> None:
    """A `stream-iter` body step (item 130 Slice 4): `every <x> in <sub> { … }`,
    the async-iteration form, on the ts tier's async-generator body.

    The whole form is the three operations Slice 1 shipped, so it adds no
    runtime primitive and no new teardown accounting (mirrors
    backends/python/emit.py `_ComponentEmitter._stream_iter`):

        while (true) {
          const <x> = await <sub>.next()
          yield () => {}   // iteration boundary (A1)
          if (host.Stream.isClosed(<x>)) break
          <body>
        }

    Three properties carry the guarantee, each a line above: the `yield` sits
    immediately after the await (exactly as the plain `await` step emits it), so
    a divert while the consumer is parked abandons the loop; a `Closed` terminal
    ENDS the loop rather than entering the body (a terminal is not an item); a
    `Faulted` terminal is NOT tested for, because `next` THROWS `StreamFaulted`
    — it propagates out of the loop and out of the generator, the activation
    fails, and the accumulated prefix reverts LIFO with the subscription bracket
    on it, which CLOSES the subscription (A8, §4.7).

    Slice 5's typed-event handler (`on <Event> as <x> in <sub>`) is THIS loop
    with one gate added between the terminal test and the body:

        const <c> = host.Stream.contract(<name>, <schema>, <key>, <window>)
        while (true) {
          const <x> = await <sub>.next()
          yield () => {}                   // iteration boundary (A1)
          if (host.Stream.isClosed(<x>)) break
          if (!<c>.admit(<x>, <where>)) continue
          <body>
        }

    Where each line sits is the argument that the contract costs the guarantee
    nothing (mirrors backends/python/emit.py `_ComponentEmitter._stream_iter`):
    the contract is built ONCE above the loop, so the dedup memory is constant in
    the length of the stream, not one entry per item (§4.7); the gate is AFTER
    the await and its `yield`, so the iteration boundary a divert-while-parked
    depends on stays where Slice 4 put it; and after the terminal test, so a
    `Closed` still ends the loop without being validated as an item. A schema
    violation THROWS `StreamFaulted` out of `admit` — the same terminal a
    provider abort delivers — which the loop does not catch, so the activation
    fails and the prefix reverts LIFO with the subscription bracket on it (§6,
    A8). The plain `every … in` carries no `event` key and lowers as before."""
    scope = ctx.component_scope
    item = scope.bind(step.get("bind"))
    subject = _expr(step.get("subject"), ctx)
    body = step.get("body") or []
    if not body:  # pragma: no cover — the parser rejects an empty body
        raise EmitError("an `every … in` body is empty")
    gate = None
    contract = step.get("event")
    if contract is not None:
        # name/key stay RAW (validated, never mangled): the key indexes the
        # delivered item's raw field, and the schema's properties are keyed the
        # same way, so a mangle here would break the runtime lookup. Mirrors the
        # py emitter, whose `_ident` validates without renaming.
        name = _raw_ident(contract.get("name"), "event name")
        key = _raw_ident(contract.get("key"), "event key")
        window = contract.get("window")
        if not isinstance(window, int) or window < 1:
            raise EmitError(
                f"event {name!r} has a non-positive dedup window {window!r} — "
                "the window is bounded by construction")
        ctx._counter[0] += 1
        gate = f"_revlEvent{ctx._counter[0]}"
        schema = json.dumps(contract.get("schema"))
        lines.append(
            f"{indent}const {gate} = host.Stream.contract("
            f"{_string(name)}, {schema}, {_string(key)}, {window})")
    lines.append(f"{indent}while (true) {{")
    lines.append(f"{indent}  const {item} = await {subject}.next()")
    lines.append(f"{indent}  yield () => {{}}  // iteration boundary (A1)")
    lines.append(f"{indent}  if (host.Stream.isClosed({item})) break")
    if gate is not None:
        where = f"{component.get('name')}: on {name}"
        lines.append(
            f"{indent}  if (!{gate}.admit({item}, {_string(where)})) continue")
    for inner in body:
        _component_step(inner, component, services, ctx, indent + "  ", lines, frame_var)
    lines.append(f"{indent}}}")


def _config_interface(component: dict) -> list[str]:
    fields = component.get("config") or []
    if not fields:
        return []
    name = component["name"]
    lines = [f"export interface {name}Config {{"]
    for field in fields:
        # The interface property must be keyed by the RAW field name (a reserved
        # word as a quoted key), NOT `_mangle`d: the value the runtime stores and
        # the `config.<field>` read both use the raw key (`_prop_key`/`_member`),
        # so a mangled `static_?: T` here declared a property that neither the
        # supplied config nor the read ever names.
        fname = _prop_key(field.get("name"), "config field")
        ts_type = TYPE_MAP.get(field.get("type"), "any")
        if field.get("default") is not None:
            rendered = _comment_text(json.dumps(field["default"]))
            lines.append(f"  /** default: {rendered} */")
            lines.append(f"  {fname}?: {ts_type}")
        else:
            lines.append(f"  {fname}: {ts_type}")
    lines.append("}")
    return lines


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


def _component(component: dict, services: dict, doc_ctx: "_Ctx") -> list[str]:
    name = _ident(component.get("name"), "component")
    # The placement spec names the component to the runner, so its spelling is
    # host-visible and cannot be renamed (issue #3127). This is the cordis
    # module's own family; the temporal target reserves the names its workflow
    # module reads in `emit_temporal.py` (#3375), so the check lives here and
    # not in the `_ident` both targets share.
    _refuse_module_collision(component.get("name"), "component",
                             "a JS global or emitted helper")
    _refuse_required_stream(component, "cordis-ts")
    requires = component.get("requires") or {}
    provides = component.get("provides") or {}
    fields = component.get("config") or []
    # v2: realm placements and intercept metadata (docs/design-v2-realms.md)
    isolate = component.get("isolate") or {}
    intercept = component.get("intercept") or {}
    # item 167: routed requires (item 162's `routes` IR).
    routes = component.get("routes") or {}

    for local, service in requires.items():
        # issue #1914: the emitted `ctx.<field>` is the MANGLED spelling of the
        # key; the key itself stays the wiring identity in the IR and in every
        # G2 check below.
        _ident(_host_key(local), "requirement")
        _reject_service_key(_host_key(local), "requirement", name)
        if service not in services:
            raise EmitError(f"requirement {local!r} names unknown service {service!r}")
    for key, service in provides.items():
        _ident(_host_key(key), "provision key")
        _reject_service_key(_host_key(key), "provision", name)
        if service not in services:
            raise EmitError(f"provision {key!r} names unknown service {service!r}")
    for key in isolate:
        if key not in requires and key not in provides:
            raise EmitError(f"{name}: isolate key {key!r} is not declared")
    for key in intercept:
        if key not in requires:
            raise EmitError(f"{name}: intercept key {key!r} is not a requirement")
    for key in routes:
        if key not in requires:
            raise EmitError(f"{name}: routed key {key!r} is not a requirement")

    lines = _config_interface(component)
    lines.append(f"export const {name} = {{")
    lines.append(f"  name: {_string(name)},")
    # item 167: routed keys never enter the inject gate — they have no
    # single-realm provider (the workers live in the named realms), so a fiber
    # waiting on one would pend forever. The router proxy resolves them lazily.
    inject_keys = [k for k in requires if k not in routes]
    if intercept:
        # v2: dict-form inject — non-null values are copied into the fiber
        # context's intercept chain (the consumer-declared d(k)); null marks a
        # required-but-not-intercepted key. `intercept` is keyed by the raw
        # wiring identity, the JSON key is the runtime's host spelling
        # (issue #1914).
        inject = {_host_key(key): intercept.get(key) for key in inject_keys}
        lines.append(f"  inject: {_json(inject)},")
    else:
        inject = ", ".join(_string(_host_key(k)) for k in inject_keys)
        lines.append(f"  inject: [{inject}],")
    if provides:
        keys = ", ".join(_string(_host_key(k)) for k in provides)
        lines.append(f"  provide: [{keys}],")
    handoff = component.get("handoff")
    if isinstance(handoff, dict) and handoff.get("key"):
        # item 53: the declared state contract, carried onto the emitted
        # component so a swap engine can correlate predecessor and successor
        # by the key they provide and capture its live state before teardown
        # (docs/state-handoff.md; runtime.ts `swapProvider`). Additive: a
        # component with no `handoff` emits exactly as before. The key takes
        # the same host spelling the `provide` row above uses.
        decl = f"{{ key: {_string(_host_key(handoff['key']))}"
        if handoff.get("type"):
            decl += f", type: {_string(handoff['type'])}"
        decl += " }"
        lines.append(f"  handoff: {decl},")

    # item 131: a body containing an `await` step (or an async-flagged
    # `effect`/`let-effect`/`emit` — an awaited acquisition or emission) compiles
    # to an async generator, whose awaited acquisitions land on LATER microtask
    # turns, AFTER a synchronous `apply` would already have returned. `apply`
    # must therefore be `async` and `await` that effect (see the `await
    # ctx.effect(...)` site below) so the fiber only reaches ACTIVE — and
    # `fiber.await()` only resolves — once the awaited acquisition has landed,
    # exactly as the py tier's await-to-ACTIVE waits for it. Timer steps are
    # excluded: a timer's async flag colors its OWN runtime-awaited firing (item
    # 170), not the activation body generator.
    is_async = any(
        step.get("step") in ("await", "stream-iter")
        or (step.get("step") in ("effect", "let-effect", "emit")
            and step.get("async"))
        for step in component.get("body") or []
    )
    apply_kw = "async apply" if is_async else "apply"

    if fields:
        # issue #223: cordis derives the arity of `ctx.plugin(C)` from this
        # parameter — `Spread<T> = undefined extends T ? [config?: T] : [config: T]`
        # — so a required `rawConfig` makes the config argument MANDATORY at
        # every call site. That is only true when some field has no default:
        # `host.applyConfigDefaults` takes `object | undefined` and throws only
        # for a `required` field, so a component whose every field defaults is
        # loadable as `ctx.plugin(C)` and ran that way in the suite while the
        # emitted signature said it could not. Optional here iff optional there.
        all_defaulted = all(f.get("default") is not None for f in fields)
        config_param = (
            f"rawConfig?: {name}Config" if all_defaulted
            else f"rawConfig: {name}Config"
        )
        lines.append(f"  {apply_kw}(ctx: Context, {config_param}) {{")
        spec_parts = []
        for field in fields:
            # Keyed through `_prop_key` — the SAME sanitizer the interface and
            # the `config.<field>` read use — so the spec key, the interface
            # property, and the read all name one identifier. A reserved word
            # becomes a quoted key here too; a non-reserved field is unchanged.
            fname = _prop_key(field["name"], "config field")
            # item 256 Slice 3 / 421 F6: a field declared `Secret[T]` is stamped
            # so the runtime keeps its value out of the `<Component>.config`
            # trace line while still handing the real value to the component.
            # Emitted only when the author declared one, so every existing
            # module stays byte-identical.
            mark = ", secret: true" if field.get("secret") else ""
            if field.get("default") is not None:
                spec_parts.append(
                    f"{fname}: {{ default: {_literal(field['default'])}{mark} }}"
                )
            else:
                spec_parts.append(f"{fname}: {{ required: true{mark} }}")
        spec = ", ".join(spec_parts)
        lines.append(
            f"    const config = host.applyConfigDefaults({_string(name)}, "
            f"rawConfig, {{ {spec} }}) as Required<{name}Config>"
        )
    else:
        lines.append(f"  {apply_kw}(ctx: Context) {{")

    # item 243 Slice 2b: the activation's teardown accumulator. `_needs_frame`
    # is the SENTINEL gate — only a transactional (witnessed) or compensation
    # entry needs `begin`/`drain`, and that is unchanged. `_has_bracket` is
    # the RESIDUE gate: a bracket-only component still builds the Frame, with
    # no sentinels, purely so `Frame.bracket` has somewhere to record a
    # Phase-1 `bracket-fault` (see `_bracket_yield`). Building it is
    # side-effect-free (the constructor reads two env bounds and joins a
    # WeakMap), so teardown behaviour is unchanged for those components except
    # that a raising inverse is now caught instead of starving every
    # earlier-registered entry.
    # item 53: a component that declares a `handoff` always builds the Frame,
    # it is where `track()` records the state vector a swap captures, even if
    # an acquisition shape `_has_bracket` does not see (the emitted `track` is
    # itself conditional on the acquisition, so this only guarantees the frame).
    needs_frame = _needs_frame(component, doc_ctx)
    declares_handoff = (isinstance(component.get("handoff"), dict)
                        and bool(component["handoff"].get("key")))
    frame_var = ("$revl_frame"
                 if (needs_frame or _has_bracket(component) or declares_handoff)
                 else None)
    if frame_var is not None:
        lines.append(f"    const {frame_var} = new Frame(ctx, {_string(name)})")

    # item 167: build one router proxy per routed key before the body, so a
    # provide-method reading `<key>` fans each call out across its worker realms
    # (round-robin/least_loaded, re-resolving liveness per call).
    for key in routes:
        route = routes[key]
        realms = "[" + ", ".join(_string(r) for r in route.get("realms") or []) + "]"
        strategy = _string(route["strategy"]) if route.get("strategy") else "undefined"
        lines.append(
            f"    const _revl_route_{_ident(_host_key(key), 'requirement')} = "
            f"revlRouter(ctx, {_string(_host_key(key))}, {realms}, {strategy})"
        )

    # One generator per body: cordis runs disposers of a single effect
    # strictly sequentially (LIFO); top-level fiber effects would be
    # disposed concurrently (see REPORT.md, finding 1). A body containing
    # an `await` step compiles to an async generator (v1/A1) — see the
    # `is_async` computation above the `apply` signature (item 131), which also
    # made `apply` `async`.
    generator = "async function*" if is_async else "function*"
    # item 131: an async body's `ctx.effect(async function* ...)` drives its
    # awaited acquisitions on LATER microtask turns, so the acquisitions
    # themselves (ACQ B in async_effect_composition) and the disposers the
    # generator yields land AFTER a synchronous `apply` would have returned.
    # `ctx.effect(...)` returns a thenable wrapper whose `.then` resolves only
    # once that async generator has run to completion — but the wrapper is a
    # FUNCTION, so returning it from `apply` makes cordis' fiber-body runner
    # collect it as a plain disposer (`_execute`, `typeof effect === "function"`,
    # node_modules/cordis:809) and never await it. So `await` the wrapper inside
    # an `async apply`: `apply` then returns a real Promise, which `_execute`
    # DOES chain onto (`"then" in effect`, :814), so `_reload` (and thus
    # `fiber.await()`) resolves only after the awaited acquisition has landed —
    # exactly as the py tier's await-to-ACTIVE waits for it. The wrapper is
    # already registered for disposal by the `ctx.effect` call itself
    # (node_modules/cordis:892), so awaiting its VALUE does not dispose it; LIFO
    # teardown across the suspension is unchanged. A SYNC body's generator runs
    # to completion synchronously inside `ctx.effect`, so it stays a bare,
    # non-awaited statement (unchanged, byte-identical for every prior program).
    effect_stmt = "await " if is_async else ""
    lines.append(f"    {effect_stmt}ctx.effect({generator} () {{")
    # item 243 Slice 2b: two sentinel yields bracket the ordinary steps, ONLY
    # when this component needs `Frame` at all (see above). `begin` yielded
    # FIRST -> disposed LAST (cordis LIFO): on abort it is the Phase-2
    # post-unwind hook; `drain` yielded LAST -> disposed FIRST, only reached
    # if the body ran to completion, and is the commit signal every
    # earlier-registered entry reads at its OWN disposal time. See
    # runtime.ts's Frame section doc for the full mechanism.
    if needs_frame:
        lines.append(f"      yield {frame_var}.begin")
    lines.extend(_component_body(component, services, "      ", doc_ctx, frame_var))
    if needs_frame:
        lines.append(f"      yield {frame_var}.drain")
    lines.append(f"    }}, {_string(name + '.body')})")
    lines.append("  },")
    if isolate:
        # v2: realm placements, applied by runtime.plug() BEFORE ctx.plugin —
        # the fiber's context chain is fixed at plugin time.
        lines.append(f"  isolate: {_json(isolate)},")
    lines.append("}")
    return lines



# ---------------------------------------------------------------------------
# v2.0 (ir_version 3): types & pure functions (docs/syntax-2.0.md §2–§3)
# ---------------------------------------------------------------------------

_TS_V3_TYPE = {
    # Int is `bigint` — see TYPE_MAP for why. Float is a separate type.
    "Int": "bigint",
    "Int32": "number",  # a double holds every i32 exactly (docs/arithmetic.md)
    "Float": "number",
    "Bool": "boolean",
    "Str": "string",
    "Bytes": "Uint8Array",
    "Unit": "void",
    # `Any` is the type algebra's wildcard for values whose static type only
    # the runtime knows (stdlib/json.rvl `json_parse(s: Str) -> Any`). It maps
    # to TS `any`, not `unknown`: `any` is assignable in both directions, so a
    # parsed `Any` flows into a typed position (`let tc: ToolCall =
    # json_parse(s)`) *and* supports field access (`tc.name`) under `strict`,
    # which `unknown` would reject. Without this entry `_ts_v3_type("Any")`
    # fell through to `_ident` and emitted a bare `Any` that `tsc` rejects with
    # `Cannot find name 'Any'` in every non-signature position (roadmap 79).
    "Any": "any",
    # `Value` (stdlib/value.rvl, docs/stdlib-value.md) is the NAMED erased-
    # dynamic builtin, never a DECLARED type: a record field or service
    # signature naming it fell through to `_ident` and emitted a bare `Value`
    # that `tsc` rejects with `Cannot find name 'Value'` (issue #3019). It is
    # the same host erasure `Any` takes, so it is TS's `any` in every position.
    "Value": "any",
    # `Never` is the empty type; TS spells it `never`.
    "Never": "never",
}

_TS_V3_BIN_OPS = {
    "==": "===", "===": "===", "!=": "!==", "!==": "!==",
    "<": "<", ">": ">", "<=": "<=", ">=": ">=",
    "+": "+", "-": "-", "*": "*", "/": "/", "%": "%",
    "&&": "&&", "||": "||",
    # Int32 bitwise operators (item 366, docs/arithmetic.md). Int32 is a JS
    # `number`, and JS's `& | ^ << >>` all coerce to a signed 32-bit int, mask a
    # shift count to its low 5 bits (mod 32), and return a signed i32 `number` —
    # which is exactly the Int32 semantics, so no `revlI32` re-wrap is needed.
    # `>>` is the arithmetic (sign-propagating) shift (`>>>` would be logical).
    "&": "&", "|": "|", "^": "^", "<<": "<<", ">>": ">>",
}

_HOST_ROOTS = {"Pool", "Map", "Job"}
_BUILTIN_CONSTRUCTORS = {"Some", "None", "Ok", "Err"}

# item 416a: host roots this tier's `runtime.ts` does NOT implement. A `host.<X>`
# call is emitted verbatim against whatever `host` supplies, so a root with no
# runtime behind it produced a program that compiled here and died in the
# consumer's own build with a name error — a SILENT EMIT where the design
# promises a refusal. Refuse the whole root, in the shape wasm uses, and name
# the tiers that do carry it.
#
# item 130 (roadmap #81): `Stream` graduated OFF this table — `runtime.ts` now
# carries a real `Stream`/`StreamSource`/`Subscription`/`StreamStage` runtime
# (the same async-generator mirror the py reference runs, design §4.6), so
# `Stream.source()` / `subscribe` / `merge`, the `every … in` iteration form and
# the `on … as` typed-event handler (its `Stream.contract` schema-and-dedup gate,
# Slice 5) and the §4.5 last-n `replay(<n>)` backlog all lower here. The durable
# `replay(from: …)` cursor is still the py reference tier's, refused by name in
# `_replay_count`.
_UNIMPLEMENTED_HOST_ROOTS: dict = {
}


def _refuse_missing_host_root(fn: str) -> None:
    """Refuse a host builtin whose ROOT this tier has no runtime for, instead of
    emitting a call against a name the target does not define."""
    root = fn.split(".")[0]
    reason = _UNIMPLEMENTED_HOST_ROOTS.get(root)
    if reason is not None:
        raise EmitError(f"`{fn}` {reason}")

_V3_ATOMIC_KINDS = {"var", "field", "index", "call", "lit"}


def _split_v3_types(inner: str) -> list[str]:
    """Split a type list on its top-level commas.

    Braces nest like brackets, so a structural record type (`{a: Int, b: Str}`)
    stays one part when it is a type argument or a field value (issue #2297)."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in inner:
        if ch in "[({":
            depth += 1
        elif ch in "])}":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current).strip())
    return parts


def _ts_v3_type(type_name: object) -> str:
    """v3 surface type -> TS type (docs/syntax-2.0.md §2)."""
    if type_name is None:
        return "void"
    if not isinstance(type_name, str) or not type_name.strip():
        return "unknown"
    name = type_name.strip()
    if name in _TS_V3_TYPE:
        return _TS_V3_TYPE[name]
    if name.startswith("{") and name.endswith("}"):
        return _ts_v3_record_type(name)
    fn = _split_fn_type(name)
    if fn is not None:
        # revl `(Int, Str) -> Bool` is TS `((a0: number, a1: string) => boolean)`.
        # TS function types *require* parameter names and revl's do not carry
        # them, so positional placeholders are supplied; they are not
        # observable anywhere (docs/function-types.md).
        params, returns = fn
        rendered = ", ".join(f"a{i}: {_ts_v3_type(p)}" for i, p in enumerate(params))
        return f"(({rendered}) => {_ts_v3_type(returns)})"
    if "[" in name:
        base = name[: name.index("[")]
        inner = name[name.index("[") + 1: name.rindex("]")]
        args = _split_v3_types(inner)
        if base == "Opt":
            return f"{_ts_v3_type(args[0])} | undefined"
        if base == "List":
            return _ts_v3_list_type(_ts_v3_type(args[0]))
        if base == "Map":
            return f"Map<{_ts_v3_type(args[0])}, {_ts_v3_type(args[1])}>"
        if base == "Task":
            # issue #3968: a started call's handle, the runtime's class
            return f"RevlTask<{_ts_v3_type(args[0])}>"
        if base == "Result":
            # tagged, matching the `adt`-node runtime shape `{ kind, value }`
            return (f'{{ kind: "Ok"; value: {_ts_v3_type(args[0])} }}'
                    f' | {{ kind: "Err"; value: {_ts_v3_type(args[1])} }}')
        if base == "Async":
            # item 92: an async function-type return `(…) -> Async[T]` renders
            # `Promise<T>`, so a colored callback parameter types as
            # `((a0: …) => Promise<T>)` through the FN branch above, and its
            # awaited call sites line up with the `Promise` it returns.
            return f"Promise<{_ts_v3_type(args[0])}>"
        return base + "<" + ", ".join("unknown" for _ in args) + ">"
    return _ident(name, "type name")


def _ts_v3_list_type(elem: str) -> str:
    """`T[]`, with a union element parenthesised (issue #2297).

    `Opt[T]` and `Result[T, E]` render as unions, and `[]` binds tighter than
    `|`, so `List[Opt[Int]]` written as `bigint | undefined[]` would mean a
    bigint or an array of undefined. Only a `|` at the top level counts: one
    inside a record, a `Map<...>` or a function type is already enclosed."""
    depth = 0
    for i, ch in enumerate(elem):
        if ch in "([{<":
            depth += 1
        elif ch in ")]}" or (ch == ">" and elem[i - 1:i] != "="):
            depth -= 1
        elif ch == "|" and depth == 0:
            return f"({elem})[]"
    return f"{elem}[]"


def _ts_v3_record_type(name: str) -> str:
    """A structural record type `{a: Int, b: List[Str]}` -> `{ a: bigint; b: string[] }`.

    The checker gives this spelling to a record literal with no declared type.
    It reaches a signature when a block match arm captures such a binding, or
    returns one, and the arm is lifted into a helper fn (issue #2297). Each
    field type goes back through `_ts_v3_type`, so nested records, lists and
    generics close correctly. A field key is a property key, so it is written
    by `_prop_key`, the same as in a declared record's interface."""
    inner = name[1:-1].strip()
    if not inner:
        return "{}"
    fields = []
    for part in _split_v3_types(inner):
        key, _, ftype = part.partition(":")
        fields.append(f"{_prop_key(key.strip(), 'record field')}: "
                      f"{_ts_v3_type(ftype.strip())}")
    return "{ " + "; ".join(fields) + " }"


class _Ctx:
    """The single rendering context threaded through `_expr` for both dialects.

    It carries the document-level 2.0 type context — the type/function/extern
    names, the variant case names, and the shared match-temp counter — AND an
    optional `component_scope`: the component `_Scope` in effect while
    rendering a component or method body, or None in a pure 2.0 fn/test body.
    The component-dialect kinds (`req`/`config`/`name`/`host`/`format`) resolve
    against that scope; the 2.0 kinds ignore it.

    `with_scope` returns a *view* that shares the type context and the counter
    cell but rebinds `component_scope`, so entering a method or match-arm body
    is cheap and never desynchronises the match-temp numbering.
    """

    def __init__(self, types: dict, functions: list, externs: list,
                 component_scope=None, counter=None, in_async=False,
                 services: dict = None) -> None:
        self.types = types or {}
        # item 141: async service operations, keyed `(service, method)`. An
        # emission of one through a req key (`emit agent.run_in(...)`) returns a
        # Promise on this tier; the await-seed in `_expr`'s component-`call`
        # branch awaits it wherever it lands in an async body — including a
        # NESTED expression position such as a ternary arm — so no Promise leaks
        # un-awaited (e.g. into a template string). Mirrors py's
        # `_PY_ASYNC_SVC_OPS`.
        self.async_ops: set = {
            (svc, method)
            for svc, spec in (services or {}).items()
            for method, mspec in (spec.get("methods") or {}).items()
            if mspec.get("async")
        }
        self.function_names = {fn.get("name") for fn in functions or []}
        self.extern_names = {ext.get("name") for ext in externs or []}
        # item 259 slice 3: the service specs and the extern IR by name, so the
        # fan-out gate reads `idempotent` / `undo_idempotent` the way py does,
        # and the per-component fan-out plan (set on the document context by
        # `_emit_v3`; empty everywhere else, so emission is unaffected).
        self.services: dict = dict(services or {})
        self.externs_by_name: dict = {ext.get("name"): ext for ext in externs or []}
        self.parallel_plan: dict = {}
        # issue #1369: the computer-use externs and the provide methods that
        # run in a call scope (`_ui_transaction_facts`), set on the document
        # context; empty everywhere else, so emission is unaffected.
        self.ui_externs: set = set()
        self.ui_scopes: dict = {}
        # issue #273: local name -> TS type for the bindings of the body being
        # rendered that are introduced as `[]`. Empty in every context that has
        # not run the pre-pass, which emits exactly as before.
        self.empty_list_types: dict = {}
        # item 243 (docs/design/243-witnessed-externs.md): witnessed externs by
        # name, so a call site can be recognised as a transactional effect and
        # register its DECLARED inverse (not a site-spelled one) into the
        # Frame accumulator. Mirrors backends/python/emit.py's
        # `_ComponentEmitter.witnessed`. Absent/empty for every program that
        # uses no witnessed extern, so their emission is unaffected.
        self.witnessed = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "witnessed"
        }
        # item 254: emission externs that DECLARE their own `compensate`, by
        # name. Every `emit` of one registers that compensation, at whatever
        # site the emit sits (issue #1592). Mirrors backends/python/emit.py's
        # `_ComponentEmitter.compensated`; empty for a document with no such
        # extern, so its emission is unaffected.
        self.compensated = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "emission" and ext.get("compensate") is not None
        }
        # issue #1511: a call to one of those externs in any OTHER position (a
        # `let`, a `return`, an argument, a nested operand) registers through
        # `_declared_call`: inside a provide method on the component's frame
        # (`comp_frame`, with `comp_site` naming the method). Any other
        # component position is refused by name, never dropped.
        self.comp_frame: Optional[str] = None
        self.comp_site: Optional[str] = None
        # the call node an `emit` statement registers itself (`_emit_ctx`)
        self.declared_statement: Optional[dict] = None
        # async callables (roadmap item 80): call sites naming one are awaited
        # (docs/design/async-extern.md §5). Seeded from async externs *and*
        # phase-2 async-colored module fns (both carry `"async": True` on their
        # IR entry, stamped by the frontend fixed point) — so a call to a
        # colored helper from another async context is awaited just like an
        # extern call. `in_async` tracks whether the body currently being
        # rendered may await (an `async fn` provide method, or a colored fn).
        self.async_names = {ext.get("name") for ext in externs or []
                            if ext.get("async")} | {
                            fn.get("name") for fn in functions or []
                            if fn.get("async")}
        # async value locals (roadmap item 92): the *parameters* of the body
        # currently rendered whose declared type is an async function type
        # `(…) -> Async[T]`. A call through one returns a `Promise<T>` and is
        # awaited just like a named async callable — but it is a per-body set
        # (a local name), not a document-level one, so it is threaded through
        # `with_scope`, not seeded here.
        self.async_locals: set = set()
        self.in_async = in_async
        # item 141: are we rendering INSIDE an arrow body? An async arrow renders
        # `async (…) => (<tail>)` and returning a Promise from it flattens, so the
        # await-seed stays OUT of arrow bodies — keeping the item-92 async-arrow
        # shape byte-identical and matching the py backend's arrow suppression.
        self.in_arrow = False
        # issue #3968: are we rendering the call a `start` node hands to the
        # frame? The three await seeds below stay out for THAT node only (its
        # arguments are the body's own and keep their seeds), so the started
        # call's Promise reaches `Frame.start` unsettled.
        self.start_node = None
        # argument nodes a hoisting `start` already rendered, by `id` -> the
        # parameter that stands for each
        self.hoisted: dict = {}
        # issue #2904: does the body being rendered declare the `$revl_i64`
        # temp, so an Int `+ - *` or unary `-` may test its bound inline? True
        # only in a module fn or test body (`_emit_ts_functions`,
        # `_emit_ts_tests`); an arrow or match IIFE nested in one resets it.
        self.i64_tmp = False
        self.case_names: set[str] = set()
        for spec in self.types.values():
            if spec.get("kind") == "variant":
                for case in spec.get("cases") or []:
                    self.case_names.add(case.get("name"))
        # A one-cell list so every derived view shares the same counter.
        self._counter = counter if counter is not None else [0]
        self.component_scope = component_scope

    def new_match_tmp(self) -> str:
        # `$` is not in revl's identifier alphabet, so this cannot collide.
        self._counter[0] += 1
        return f"$revl_match_{self._counter[0]}"

    def with_scope(self, scope, in_async=None, async_locals=None,
                   in_arrow=None, empty_list_types=None,
                   i64_tmp=None) -> "_Ctx":
        view = _Ctx.__new__(_Ctx)
        view.types = self.types
        view.function_names = self.function_names
        view.extern_names = self.extern_names
        view.services = self.services
        view.externs_by_name = self.externs_by_name
        view.parallel_plan = self.parallel_plan
        view.ui_externs = self.ui_externs
        view.ui_scopes = self.ui_scopes
        view.empty_list_types = (self.empty_list_types
                                 if empty_list_types is None else empty_list_types)
        view.witnessed = self.witnessed
        view.compensated = self.compensated
        view.comp_frame = self.comp_frame
        view.comp_site = self.comp_site
        view.declared_statement = self.declared_statement
        view.async_names = self.async_names
        view.async_ops = self.async_ops
        view.async_locals = self.async_locals if async_locals is None else async_locals
        view.in_async = self.in_async if in_async is None else in_async
        view.in_arrow = self.in_arrow if in_arrow is None else in_arrow
        view.start_node = self.start_node
        view.hoisted = self.hoisted
        view.i64_tmp = self.i64_tmp if i64_tmp is None else i64_tmp
        view.case_names = self.case_names
        view._counter = self._counter
        view.component_scope = scope
        return view

    def with_compensation_frame(self, frame_var: Optional[str],
                                site: Optional[str]) -> "_Ctx":
        """A view rendering a provide-method body: a call to an extern that
        declares a `compensate` registers it on *frame_var*."""
        view = self.with_scope(self.component_scope)
        view.comp_frame = frame_var
        view.comp_site = site
        return view

    def with_declared_statement(self, node: dict) -> "_Ctx":
        """A view rendering an `emit` statement whose call *node* the
        statement itself registers (see `_emit_ctx`)."""
        view = self.with_scope(self.component_scope)
        view.declared_statement = node
        return view


def _v3_var(node: dict, ctx: "_Ctx") -> str:
    name = node.get("name")
    # a keyword-named local/function/case is renamed at its *use* the same way
    # `_ident` renamed it at its declaration; the host roots take the
    # `host.<name>` branch (their names are never keywords) (item 165)
    if name in ctx.function_names or name in ctx.extern_names or name in ctx.case_names:
        return _ident(name, "name")
    # anything else is a local: a `let`, a parameter, a binder (issue #3179)
    mangled = _ident(name, "local")
    if name in _HOST_ROOTS:
        return f"host.{name}"
    if name == "None":
        return "undefined"
    if name in ("Some", "Ok", "Err"):
        return "((value) => value)"
    return mangled


def _ts_builtin(method, target: str, args: list, arg_nodes: list, ctx: "_Ctx",
                recv: str | None = None) -> str:
    """The stdlib surface (docs/stdlib-2.0.md) as idiomatic TS; `push` and
    `concat` are persistent (value semantics), matching the py backend.

    This is the tier's widest Int boundary. revl types `length`, `indexOf` and
    `charCodeAt` as `Int` while the underlying JS APIs answer `number`, and
    types the index arguments of `slice`, `charAt` and `repeat` as `Int` while
    JS needs a `number`. Neither direction is implicit in JS, so both convert
    here — `BigInt(...)` on the way out, `Number(...)` on the way in.
    """
    if method in ("done", "result", "cancel"):
        # `Task[T]` (issue #3968): the runtime handle carries the three verbs
        return f"{target}.{method}()"
    # `Str` methods count and index in Unicode code points (docs/strings.md);
    # the JS UTF-16 APIs would count code units. `length`/`slice`/`indexOf` are
    # shared with List/Bytes, so they route through helpers that dispatch on
    # the receiver at runtime; `charAt`/`charCodeAt` are Str-only.
    if method == "length":
        return f"revlLen({target})"
    if method == "push":
        return f"[...{target}, {args[0]}]"
    if method == "slice":
        return f"revlSlice({target}, {args[0]}, {args[1]})"
    if method == "charAt":
        return f"revlCharAt({target}, {args[0]})"
    if method == "charCodeAt":
        return f"revlCharCodeAt({target}, {args[0]})"
    # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
    # the Unicode scalar at index i, via the same astral-aware helper as
    # charCodeAt (JS `.charCodeAt` would answer a lone surrogate).
    if method == "codepoint_at":
        return f"revlCharCodeAt({target}, {args[0]})"
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char): a one-code-point Str for a Unicode scalar value, "" for
    # anything else. `String.fromCodePoint` throws above U+10FFFF and hands
    # back a lone surrogate for U+D800..U+DFFF, so the range is checked first.
    # The receiver is bound once by the arrow's parameter.
    if method == "to_char":
        return ('((n: bigint): string => (n < 0n || n > 0x10FFFFn || '
                '(n >= 0xD800n && n <= 0xDFFFn)) ? "" : '
                f'String.fromCodePoint(Number(n)))({target})')
    # Integer division and modulo (docs/arithmetic.md). JS `/` is true division
    # and `%` takes the dividend's sign, so every one of these is built rather
    # than inherited — through helpers, so the divisor is evaluated once and a
    # zero divisor throws instead of yielding Infinity/NaN. Returning Infinity
    # where the checker declared `Int` is the same class of unsoundness the
    # `===`-for-equality bug was.
    if method in _TS_INT_ARITH:
        return f"{_TS_INT_ARITH[method]}({target}, {args[0]})"
    if method in _TS_CHECKED_DIV:
        return f"{_TS_CHECKED_DIV[method]}({target}, {args[0]})"
    if method in _TS_CHECKED_ARITH:
        return f"{_TS_CHECKED_ARITH[method]}({target}, {args[0]})"
    # Int/Int32 width conversions (docs/arithmetic.md). Int is a bigint and
    # Int32 a number: widening is `BigInt(...)`, narrowing goes through
    # `revlI32(Number(...))`, which re-imposes the 32-bit bound and traps.
    # `to_int` is ALSO the Str parse (FR-9, docs/stdlib-2.0.md §Str.to_int):
    # `revlParseInt` answers `bigint | undefined` — the tier's Opt[Int] —
    # rejecting empty/partial/`+`-prefixed spellings and anything out of the
    # i64 range, so `BigInt` never sees a string it would throw on.
    if method == "to_int":
        if recv == "Str":
            return f"revlParseInt({target})"
        if recv == _TS_RECV_VIA_OPT:
            # reached through `?.`, whose node carries no receiver type: split
            # the Str parse from the Int32 widen on the payload at run time.
            return f"revlOptToInt({target})"
        return f"BigInt({target})"
    if method == "to_int32":
        return f"revlI32(Number({target}))"
    if method == "concat":
        return f"{target}.concat({args[0]})"
    if method == "indexOf":
        if len(args) == 2:
            # `indexOf(v, from)` (issue #3512): `from` is a code-point (Str) or
            # element (List) index, clamped into [0, length] in the helper.
            return f"revlIndexFrom({target}, {args[0]}, {args[1]})"
        return f"revlIndexOf({target}, {args[0]})"
    if method == "split":
        # docs/stdlib-2.0.md §split: an empty separator splits by CODE POINT.
        # Native `String.prototype.split("")` walks UTF-16 code UNITS, so an
        # astral scalar (a surrogate pair) came out as two pieces — the #549
        # divergence against py/go/rust/wasm. `revlSplit` routes the empty-sep
        # case through `Array.from`, which iterates code points.
        return f"revlSplit({target}, {args[0]})"
    if method == "join":
        return f"{target}.join({args[0]})"
    if method == "repeat":
        # A NEGATIVE count is `""` — the reference tier's `x * n` answer, which
        # go, rust and java give too. JS `String.repeat` THROWS on it
        # (`RangeError: Invalid count value: -1`), so this tier was the only
        # one of the five that lower `repeat` to disagree, and it disagreed by
        # faulting where the others answered. Clamping matches the "out of
        # domain clamps into range, never faults" reading `slice` already has
        # for its bounds (docs/stdlib-2.0.md §slice).
        return (f"{target}.repeat("
                f"Math.max(0, {_int_as_number(arg_nodes[0], ctx)}))")
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith).
    # A code-point prefix of a string is a UTF-16 prefix (code-point
    # boundaries never split), so the native startsWith/endsWith are exact.
    if method == "startsWith":
        return f"{target}.startsWith({args[0]})"
    if method == "endsWith":
        return f"{target}.endsWith({args[0]})"
    # Single-character ASCII classification (item 233, docs/stdlib-2.0.md
    # §Str.is_alnum), mirroring the python backend's native forms
    # (backends/python/emit.py §is_digit/is_alpha/is_alnum/is_space) and the
    # rust backend (backends/rust/emit.py). JS `<=`/`<` on strings is UTF-16
    # code-unit lexicographic order, and code-unit order IS code-point order
    # for ASCII, so it matches python's chained string comparison exactly. It
    # stays total the same way: an empty receiver compares less than `"0"`, so
    # the verdict is `false` rather than a fault, and multi-character input
    # (outside the per-character contract) never raises. The receiver is bound
    # once by an arrow IIFE (`_rc`) — correct even when it has side effects,
    # since these builtins re-reference it — with no revl-fn call.
    if method == "is_digit":
        return f'((_rc: string) => "0" <= _rc && _rc <= "9")({target})'
    if method == "is_alpha":
        return (f'((_rc: string) => ("a" <= _rc && _rc <= "z") '
                f'|| ("A" <= _rc && _rc <= "Z"))({target})')
    if method == "is_alnum":
        return (f'((_rc: string) => ("0" <= _rc && _rc <= "9") '
                f'|| ("a" <= _rc && _rc <= "z") '
                f'|| ("A" <= _rc && _rc <= "Z"))({target})')
    # is_space: space, tab, LF, CR — equality with each element (python uses
    # tuple membership; a `String.includes` would wrongly match the empty
    # receiver, which is a substring of every string).
    if method == "is_space":
        return (f'((_rc: string) => _rc === " " || _rc === "\\t" '
                f'|| _rc === "\\n" || _rc === "\\r")({target})')
    # trim (issue #3361): both ends, over exactly the is_space set above. Not
    # the host `trim()`, whose set is the Unicode White_Space class plus
    # U+FEFF and differs from every other tier's (#3265). An index scan from
    # each end, not a regex: `/[set]+$/` retries at every interior run and is
    # quadratic on a long run of spaces inside the text. The four characters
    # are ASCII, so a UTF-16 index never splits a surrogate pair.
    if method == "trim":
        return (f'((_rc: string) => {{ let _a = 0; let _b = _rc.length; while (_a < _b) {{ const _c = _rc.charCodeAt(_a); if (_c !== 32 && _c !== 9 && _c !== 10 && _c !== 13) break; _a++ }} while (_b > _a) {{ const _c = _rc.charCodeAt(_b - 1); if (_c !== 32 && _c !== 9 && _c !== 10 && _c !== 13) break; _b-- }} return _rc.slice(_a, _b) }})({target})')
    # The UTF-8 pair (issue #3540, docs/stdlib-2.0.md §Bytes.text): a Bytes is
    # a Uint8Array here. TextDecoder's default is the replacement mode (one
    # U+FFFD per ill-formed subsequence, as python's "replace"); `ignoreBOM`
    # keeps a leading U+FEFF in the text as python does, where the default
    # would drop it. TextEncoder writes a lone surrogate as U+FFFD.
    if method == "text":
        return f'new TextDecoder("utf-8", {{ ignoreBOM: true }}).decode({target})'
    if method == "bytes":
        return f'new TextEncoder().encode({target})'
    # The Map value type (docs/stdlib-2.0.md §Map): the built-in JS Map,
    # copied on write. There is no expression-form copy, so `set` goes
    # through an immediately-applied closure: operands evaluate exactly
    # once, receiver never mutates. The operands are ARGUMENTS of the call,
    # not text inside the closure body, so a user name can never be read
    # through the closure's own temporaries (a Map named `c` used to hit the
    # temporary `c` before its initialiser ran, issue #2900).
    if method == "set":
        return (f"(<K, V>(_m: Map<K, V>, _k: K, _v: V) => "
                f"{{ const _c = new Map(_m); _c.set(_k, _v); return _c }})"
                f"({target}, {args[0]}, {args[1]})")
    if method == "lookup":
        # Map.get answers undefined when absent: exactly the Opt None case.
        return f"{target}.get({args[0]})"
    if method == "has":
        return f"{target}.has({args[0]})"
    # The iteration/remove step (docs/stdlib-2.0.md §Map). JS `.sort()` is
    # UTF-16 code-unit order, which diverges from the canonical (code-point)
    # order past U+FFFF, so the sort goes through `revlStrCmp`.
    #
    # The inline comparator this replaces split both keys into code points with
    # `Array.from` and then compared the resulting one-scalar STRINGS with `<`
    # — which is the same UTF-16 code-unit comparison, one level down. It
    # therefore still misordered exactly the boundary it was written to fix:
    # with keys `"￿"` (U+FFFF) and `"\u{10000}"`, `keys()[0]` was the astral
    # key on this tier and the U+FFFF key on python, go, rust and java.
    # `revlStrCmp` compares the scalars as numbers.
    # `size` answers number; revl Int is a bigint here, so BigInt() on the
    # way out, exactly as length does. remove copies before deleting.
    if method == "size":
        return f"BigInt({target}.size)"
    if method == "keys":
        return f"[...{target}.keys()].sort(revlStrCmp)"
    if method == "remove":
        return (f"(<K, V>(_m: Map<K, V>, _k: K) => "
                f"{{ const _c = new Map(_m); _c.delete(_k); return _c }})"
                f"({target}, {args[0]})")
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): Int is a
    # bigint on this tier, and BigInt.prototype.toString is exact decimal.
    if method == "to_str":
        return f"{target}.toString()"
    raise EmitError(f"unknown builtin method {method!r}")


def _renders_await(text: str) -> bool:
    """Does this rendered fragment actually contain an `await` operator?

    Item 435(a)/(b): the async colour has to follow what was RENDERED, because
    `ctx.in_async` answers a question about the ENCLOSING function and not
    about this expression.

    The test is the literal `"await "`, not a word-boundary regex, for two
    reasons. Every `await` this emitter writes is followed by a space
    (`(await {rendered})`, `(await (async (…`), so the substring is exact for
    the operator; and `selfhost/emit_ts.rvl` has to mirror this predicate
    byte-for-byte with no regex engine, where `Str.indexOf` is the whole
    implementation. It errs in one direction only: a stray `await ` inside a
    string literal, or one belonging to a nested `async` arrow that already
    flattens its own Promise, keeps an `async` that is not strictly needed.
    That is exactly the shape emitted before this change, so a false positive
    costs a microtask turn and can never cost correctness.
    """
    return "await " in text


def _v3_emission_call_node(node, ctx: "_Ctx") -> bool:
    """Is this IR node a call to an ASYNC service operation through a `req`?

    That is the one expression the emitter renders as a bare, un-awaited
    Promise: the `call` branch of `_expr` suppresses its await-seed inside an
    arrow (`ctx.in_async and not ctx.in_arrow`). Item 435(b) needs to tell that
    node apart from a body that evaluates to a plain value, because dropping
    `async` from an arrow is only type-preserving when the body is already the
    Promise the arrow was going to return.
    """
    if not isinstance(node, dict) or node.get("kind") != "call":
        return False
    target = node.get("target")
    if not (isinstance(target, dict) and target.get("kind") == "req"):
        return False
    scope = ctx.component_scope
    if scope is None:
        return False
    return (scope.requires.get(target.get("name")), node.get("method")) in ctx.async_ops


def _v3_arm_body(arm: dict, ctx: "_Ctx") -> str:
    """Render one match arm's body with that arm's payload binding in scope.

    In a `fn` body nothing tracks bindings, but in a component/method body the
    fallback renderer checks that every `name` resolves — and a match arm
    binds its payload for the arm body only. Without this, `match o { Found(v)
    => v }` inside a provide-method reports `v` as unbound.
    """
    bind = arm.get("bind")
    scope = ctx.component_scope
    if not bind or scope is None:
        return _expr(arm.get("body"), ctx)
    arm_scope = scope.child()
    # `.add` rather than `.bind`: the emitted arm is an IIFE parameter, which
    # shadows in TS exactly as the pattern binding shadows in revl, so this is
    # not the rebinding that single-assignment forbids. `with_scope` shares the
    # match-temp counter, so a nested match inside the arm keeps unique temps.
    arm_scope.locals.add(_ident(bind, "match bind"))
    return _expr(arm.get("body"), ctx.with_scope(arm_scope))


def _v3_do_expr(node: dict, ctx: "_Ctx") -> str:
    """A statement-block match arm (`=> { let x = …; expr }`) lowered inline in
    a provide-method body (roadmap item 361): an immediately-invoked arrow so
    the block's `let` bindings and final value live in their own scope. In an
    async method the arrow is `async` and its invocation awaited, so an async
    extern reached in the block is awaited within the method's in-flight
    window (the same async-shape the match IIFE uses for its arm arrows)."""
    if ctx.component_scope is None:
        raise EmitError("a `do` block arm requires a component/method body")
    inner = ctx.component_scope.child()
    body_ctx = ctx.with_scope(inner)
    stmts = node.get("stmts") or []
    # issue #273: annotate the arm's `[]` bindings the same way a method body's
    # are (the arm's tail is an expression, so there is no declared return).
    empty_lists = _v3_empty_list_types(stmts, None, None)
    lines: list[str] = []
    for st in stmts:
        if st.get("step") != "let":
            raise EmitError(f"unsupported step in a `do` block arm: {st.get('step')!r}")
        value = _expr(st.get("value"), body_ctx)
        name = inner.bind(st.get("name"))
        keyword = "let" if st.get("mutable") else "const"
        ann = ""
        if _v3_is_empty_list(st.get("value")):
            ann = ": " + empty_lists.get(st.get("name"), "any[]")
        lines.append(f"{keyword} {name}{ann} = {value};")
    lines.append(f"return {_expr(node.get('tail'), body_ctx)};")
    a = "async " if ctx.in_async else ""
    body = " ".join(lines)
    call = f"({a}() => {{ {body} }})()"
    return f"(await {call})" if ctx.in_async else call


def _v3_match_expr(node: dict, ctx: "_Ctx") -> str:
    tmp = ctx.new_match_tmp()
    scrutinee = _expr(node.get("scrutinee"), ctx)
    # issue #2904: the arms render inside the IIFE's own function, which does
    # not declare the Int temp; reaching the enclosing body's would turn it
    # into a closure slot, so an arm keeps the `revlI64` call.
    ctx = ctx.with_scope(ctx.component_scope, i64_tmp=False)
    arms = node.get("arms") or []

    # In an async context (an `async fn` provide method or a phase-2 colored
    # fn, docs/design/async-extern.md §3) an arm body may `await` an async
    # callable. The IIFE-and-arm-arrows the match lowers to must then be
    # `async`, and their invocations awaited, or the `await` lands in a sync
    # arrow, a tsc error.
    #
    # Item 435(a): the colour follows the RENDERED body, not the enclosing
    # function. `ctx.in_async` is true for the whole body of an async-coloured
    # `fn`, so colouring by it wrapped a match whose every arm is a bound
    # variable or a literal in a Promise that was allocated, resolved and
    # awaited around a value already in hand, measured at 2 excess microtask
    # turns and 4 excess Promise allocations per evaluation
    # (`bench/codegen/typescript/cases/match_sync_arms.ts`). An arm arrow is
    # now `async` only when that arm's body renders an `await`, and the IIFE
    # only when the assembled body does; the `await` at each call site follows
    # the same decision. The py tier reached this from the other direction
    # (`backends/python/emit.py` `_match_expr(..., awaited=…)`, item 263).
    #
    # `colour_by_text` is False inside an ARROW, where the unconditional
    # colour stays. The await-seed for a `req` emission is deliberately
    # suppressed there (`ctx.in_async and not ctx.in_arrow`, the `call` branch
    # of `_expr`), so an arm body can be an un-awaited Promise with no `await`
    # in its text and the arm arrow's own `async`/`await` pair is what resolves
    # it. De-colouring there would hand the caller a Promise for a value.
    colour_by_text = ctx.in_async and not ctx.in_arrow

    def arm_async(body: str) -> bool:
        if not ctx.in_async:
            return False
        return (not colour_by_text) or _renders_await(body)

    def wrap(body_lines: list[str]) -> str:
        # `(await ( <fn> )( <scrut> ))` when async: the await wraps the whole
        # *invocation*, not the function object. Else `( <fn> )( <scrut> )`.
        outer = ctx.in_async and (
            (not colour_by_text) or _renders_await("\n".join(body_lines)))
        a = "async " if outer else ""
        pre = "(await (" if outer else "("
        post_tail = ")" if outer else ""
        return "\n".join(
            [f"{pre}{a}({tmp}) => {{", *body_lines, f"}})({scrutinee}){post_tail}"])

    # Opt is `value | undefined` (not tagged): Some/None discriminate on
    # undefined, and Some binds the scrutinee itself.
    if any(arm.get("pattern") in ("Some", "None") for arm in arms):
        lines: list[str] = []
        wildcard = None
        for arm in arms:
            pattern = arm.get("pattern")
            body = _v3_arm_body(arm, ctx)
            if pattern == "_":
                wildcard = f"  return ({body})"
                continue
            if pattern == "None":
                lines.append(f"  if ({tmp} === undefined) return ({body})")
            else:  # Some
                bind = arm.get("bind")
                if bind:
                    b = _ident(bind, "match bind")
                    lines.append(f"  if ({tmp} !== undefined) return (await (async ({b}) => ({body}))({tmp}))"
                                 if arm_async(body)
                                 else f"  if ({tmp} !== undefined) return (({b}) => ({body}))({tmp})")
                else:
                    lines.append(f"  if ({tmp} !== undefined) return ({body})")
        lines.append(wildcard if wildcard is not None
                     else '  throw new TypeError("non-exhaustive match")')
        return wrap(lines)

    lines = [f"  switch ({tmp}.kind) {{"]
    wildcard = None
    for arm in node.get("arms") or []:
        pattern = arm.get("pattern")
        body = _v3_arm_body(arm, ctx)
        if pattern == "_":
            wildcard = f"      return ({body})"
            continue
        case = _ident(pattern, "case name")
        lines.append(f"    case {_string(case)}:")
        bind = arm.get("bind")
        if bind:
            bind = _ident(bind, "match bind")
            lines.append(f"      return (await (async ({bind}) => ({body}))({tmp}.value))"
                         if arm_async(body)
                         else f"      return (({bind}) => ({body}))({tmp}.value)")
        else:
            lines.append(f"      return ({body})")
    if wildcard is None:
        lines.append("    default:")
        lines.append('      throw new TypeError("non-exhaustive match")')
    else:
        lines.append("    default:")
        lines.append(wildcard)
    lines.append("  }")
    return wrap(lines)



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
# The self-rebind (unique-ownership) lowering, roadmap item 435 (d), on item
# 445's frontend marker.
#
# `xs = xs.push(e)` lowers through the builtin table to `[...xs, e]`, and
# `m = m.set(k, v)` to a `new Map(m)` inside an IIFE: the correct rendering of a
# PERSISTENT write, and a quadratic for the loop idiom, where the receiver is
# dead the instant the assignment lands. Item 435 (d) measured the list case
# exactly, by intercepting the array iterator so every copied element is
# observable: building n elements copies n(n-1)/2 of them, 79,800 at n=400,
# where a hand-written `xs.push(e)` copies none.
#
# A destructive lowering is only sound where nothing else can observe the write.
# Item 435 (d) proposed re-deriving that proof here ("`x` is a `var` local, not
# passed as an argument, returned, or captured anywhere in the loop body") and
# the audit declined to act on it for exactly that reason: the go and python
# tiers had each already written that rule, independently, and a further
# derivation is a further chance at a silent value-semantics bug. Item 445
# lifted the single answer into the frontend (`src/revl/ownership.py`), where it
# is also flow-sensitive, and it now rides the IR — so this tier reads a FACT
# instead of proving one.
#
# What arrives is `"unique": True` on the `assign` step: the binding owns its
# object outright at this write, so the copy is unobservable and the in-place
# call is the faithful lowering. ABSENCE MEANS "NOT PROVEN", which keeps the
# copying form the tier had before, and that form is always correct.
#
# `"unique": "copy"` is DELIBERATELY NOT HONOURED here. It marks a local born
# off another name (`var out = m`), owned only if the tier materialises a
# defensive copy at the `let` the frontend stamps `unique_birth` on — and that
# marker's two values are `"List"` and `"Map"`, where `"Map"` covers BOTH a revl
# `Map` and a record update. The python tier honours it because both are a
# `dict` there; on this tier a `Map` is a JS `Map` and a record is a plain
# object, so the birth copy would be `new Map(x)` for one and `{ ...x }` for the
# other and the marker does not say which. Guessing is not on the table for an
# aliasing fact, so those writes keep the copying form.
#
# Nothing here is `Str`: `concat` is never marked (its receiver type is not
# known at that node and a JS string cannot be mutated at all), and `push` is
# List-only (docs/stdlib-2.0.md).

# The persistent methods with an in-place JS statement, and their arity.
_TS_INPLACE_METHODS = {"push": 1, "set": 2, "remove": 1}


def _ts_inplace_write(node: dict) -> dict | None:
    """The `out = out.push(v)` value this tier may render destructively, else
    None. The frontend has already decided that the binding uniquely owns its
    object at THIS write; the receiver is its own name by construction."""
    if node.get("step") != "assign" or node.get("unique") is not True:
        return None
    value = node.get("value")
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "record_update":
        return value
    if value.get("kind") != "builtin":
        return None
    arity = _TS_INPLACE_METHODS.get(value.get("method"))
    if arity is None or len(value.get("args") or []) != arity:
        return None
    return value


def _ts_inplace_stmt(name: str, value: dict, ctx: "_Ctx") -> str:
    """The in-place statement replacing a proven-unique persistent copy.
    Operand evaluation order matches the copying form it replaces."""
    if value.get("kind") == "record_update":
        # `Object.assign` builds the whole override object BEFORE writing any
        # of it, so a swap (`{ p | x = p.y, y = p.x }`) stays simultaneous
        # exactly as the `{ ...p, .. }` spread was
        overrides = ", ".join(
            f"{_prop_key(k, 'record field')}: {_expr(v, ctx)}"
            for k, v in value.get("updates") or []
        )
        return f"Object.assign({name}, {{ {overrides} }})"
    args = [_expr(a, ctx) for a in value.get("args") or []]
    method = value["method"]
    if method == "push":
        return f"{name}.push({args[0]})"
    if method == "set":
        return f"{name}.set({args[0]}, {args[1]})"
    # `Map.remove` is TOTAL (an absent key is not an error) and `Map.delete`
    # answers a discarded boolean rather than throwing, so it is exact.
    return f"{name}.delete({args[0]})"


# ---------------------------------------------------------------------------
# issue #273: annotate a local bound to an EMPTY list literal.
#
# `let xs = []` gives TypeScript nothing to infer an element type from. TS has
# an "evolving array" analysis that rescues SOME of these — `let xs = []` whose
# only writes are `xs.push(v)` acquires `v[]` — but it gives up the moment the
# binding is READ before its type is determined, and then reports TS7034 at the
# declaration plus a TS7005 per read. Two shapes the emitter produces routinely
# land there:
#
#   * the persistent-append lowering, `xs = [...xs, v]`. The spread is a read of
#     `xs`, so the evolving analysis never starts. (This is why the item-445
#     unique markers — which turn that into an in-place `xs.push(v)` where the
#     old value is provably dead — *reduced* the failure count without removing
#     it: they change which shape is emitted, not whether the bare `[]` is
#     typed.)
#   * a binding that is only ever returned or iterated, never pushed to.
#
# `typecheck-generated` exists to prove this tier emits TypeScript that actually
# typechecks, so the fix belongs here rather than in a config. The pre-pass
# below recovers the surface type from the rest of the body and the emitter
# annotates the `let` with it. It is deliberately partial: where the IR does not
# make the type certain it falls back to `any[]`, which is still a DETERMINED
# type (no TS7034/TS7005) and no worse than the implicit `any[]` TypeScript was
# inferring anyway — never a guessed concrete type, which could reject a program
# the frontend accepted.
# ---------------------------------------------------------------------------

def _v3_is_empty_list(node: object) -> bool:
    """`[]` — a list literal with no items, the shape TS cannot type."""
    return (isinstance(node, dict) and node.get("kind") == "list"
            and not node.get("items"))


def _v3_dicts(node: object):
    """Every dict in an IR subtree, parents before children."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _v3_dicts(value)
    elif isinstance(node, list):
        for value in node:
            yield from _v3_dicts(value)


# `and`/`or` are spelled as the revl operators in the IR; the rest are the
# comparison set `_TS_V3_BIN_OPS` renders. All of them answer `Bool`.
_V3_BOOL_OPS = frozenset((
    "==", "===", "!=", "!==", "<", ">", "<=", ">=", "and", "or", "&&", "||"))


def _v3_list_element(surface: object) -> "str | None":
    """`List[T]` -> `T`, anything else -> None."""
    if isinstance(surface, str) and surface.strip().startswith("List["):
        inner = surface.strip()
        return inner[len("List["):inner.rindex("]")].strip() or None
    return None


def _v3_surface_type(node: object, known: dict) -> "str | None":
    """The revl surface type of an expression, when the IR makes it CERTAIN.

    Deliberately partial and conservative — it answers None rather than guess,
    because the only consumer (`_v3_empty_list_types`) turns a non-None answer
    into a type annotation on emitted code. A wrong answer would reject a
    program the frontend accepted; None just falls back to `any[]`.
    """
    if not isinstance(node, dict):
        return None
    if node.get("widen") == "Int":
        return "Int"
    kind = node.get("kind")
    if kind in ("var", "name"):
        return known.get(node.get("name") or node.get("id"))
    if kind == "lit":
        value = node.get("value")
        if isinstance(value, bool):
            return "Bool"
        if isinstance(value, int):
            return "Int"
        if isinstance(value, float):
            return "Float"
        if isinstance(value, str):
            return "Str"
        return None
    if kind == "interp":
        return "Str"
    if kind == "len":
        return "Int"
    if kind == "list":
        # the frontend stamps `expected` on a literal it checked against a
        # declared type (`var acc: List[Int] = []`) — the strongest evidence
        # there is, and the only evidence an empty literal ever carries
        if isinstance(node.get("expected"), str):
            return node["expected"]
        items = node.get("items") or []
        if not items:
            return None
        inner = _v3_surface_type(items[0], known)
        return f"List[{inner}]" if inner else None
    if kind == "bin":
        if node.get("op") in _V3_BOOL_OPS:
            return "Bool"
        operands = node.get("operands")
        return operands if isinstance(operands, str) else None
    if kind == "index":
        # a Map subscript answers the map's declared VALUE type (#957)
        if node.get("value_type"):
            return node["value_type"]
        return _v3_list_element(_v3_surface_type(node.get("target"), known))
    if kind == "builtin":
        # every list/map builtin the emitter lowers answers the RECEIVER's type
        # (`push`/`concat`/`slice`/`set`/`remove` are the persistent forms)
        if node.get("method") in ("push", "concat", "slice", "set", "remove"):
            return _v3_surface_type(node.get("target"), known)
        return None
    return None


def _v3_empty_list_types(body: object, params: object, returns: object) -> dict:
    """Local name -> TS type for every local this body binds to `[]`.

    Every such local gets an entry (`any[]` when nothing better is provable),
    so no bare `let xs = []` survives into emitted output.
    """
    empties: list = []
    for node in _v3_dicts(body):
        name = node.get("name")
        if node.get("step") in ("let", "assign") \
                and _v3_is_empty_list(node.get("value")) \
                and isinstance(name, str) and name not in empties:
            empties.append(name)
    if not empties:
        return {}

    # Forward-infer the surface type of every binding, in document order, so a
    # push of a local (`out.push(res)`) or of a loop variable can type the
    # accumulator. First writer wins — for a `[]` binding that is the literal's
    # own `expected` when the source spelled `var acc: List[Int] = []`, and
    # otherwise the first later rebind that is typeable (`xs = ys`).
    known: dict = {
        p.get("name"): p.get("type")
        for p in (params or []) if isinstance(p, dict) and p.get("type")
    }
    for node in _v3_dicts(body):
        if node.get("step") in ("let", "assign"):
            t = _v3_surface_type(node.get("value"), known)
            if t is not None:
                known.setdefault(node.get("name"), t)
        elif node.get("step") == "for":
            t = _v3_list_element(
                _v3_surface_type(node.get("iterable"), known))
            if t is not None:
                known.setdefault(node.get("bind"), t)

    resolved: dict = {}
    for name in empties:
        # (1) what the forward pass already proved about this binding.
        surface = known.get(name)
        if not _v3_list_element(surface):
            surface = None
        # (2) the declared return type, when the binding is what is returned.
        if surface is None and isinstance(returns, str) \
                and _v3_list_element(returns) \
                and any(node.get("step") == "return"
                        and isinstance(node.get("expr"), dict)
                        and node["expr"].get("kind") in ("var", "name")
                        and node["expr"].get("name") == name
                        for node in _v3_dicts(body)):
            surface = returns
        # (3) otherwise, what gets pushed into it decides the element type.
        if surface is None:
            for node in _v3_dicts(body):
                if node.get("kind") == "builtin" and node.get("method") == "push":
                    target = node.get("target")
                    args = node.get("args") or []
                    if isinstance(target, dict) \
                            and target.get("kind") in ("var", "name") \
                            and target.get("name") == name and args:
                        elem = _v3_surface_type(args[0], known)
                        if elem is not None:
                            surface = f"List[{elem}]"
                            break
        resolved[name] = _ts_v3_type(surface) if surface else "any[]"
    return resolved


def _assert_head(node: dict, expression: str) -> str:
    """`<file>:<line>: assert <source>` — where the author wrote it (issue #3499).

    Mirrors the python backend's helper: the runner prefixes `FAIL <name>:`, so
    a failing assertion names its source line before its operands. A document
    with no `source` key falls back to the caller's rendered expression.
    """
    file = node.get("file") or ""
    line = node.get("line") or 0
    where = f"{file}:{line}" if file and line else (file or (f"line {line}" if line else ""))
    head = f"{where}: assert {expression}" if where else f"assert {expression}"
    # issue #3513: a step split out of a `&&` chain names its own operand
    operand = node.get("operand") or ""
    return f"{head}\n  failed: {operand}" if operand else head


def _v3_stmt(node: dict, ctx: _Ctx, out: list[str], indent: int, *, test_mode: bool) -> None:
    step = node.get("step")
    if step in ("let", "assign"):
        name = _ident(node.get("name"), "binding")
        write = _ts_inplace_write(node)
        if write is not None:
            out.append(f"{'  ' * indent}{_ts_inplace_stmt(name, write, ctx)}")
            return
        value = _expr(node.get("value"), ctx)
        if step == "let":
            keyword = "let" if node.get("mutable") else "const"
            # issue #273: `[]` alone has no element type; annotate it.
            ann = ""
            if _v3_is_empty_list(node.get("value")):
                ann = ": " + ctx.empty_list_types.get(node.get("name"), "any[]")
            out.append(f"{'  ' * indent}{keyword} {name}{ann} = {value}")
        else:
            out.append(f"{'  ' * indent}{name} = {value}")
    elif step == "return":
        if node.get("expr") is None:
            out.append(f"{'  ' * indent}return")
        else:
            out.append(f"{'  ' * indent}return {_expr(node['expr'], ctx)}")
    elif step == "if":
        out.append(f"{'  ' * indent}if ({_expr(node['cond'], ctx)}) {{")
        for child in node.get("then") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        if node.get("else"):
            out.append(f"{'  ' * indent}}} else {{")
            for child in node["else"]:
                _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{'  ' * indent}}}")
    elif step == "while":
        _guard_frame_neutral_loop(node.get("body"))
        out.append(f"{'  ' * indent}while ({_expr(node['cond'], ctx)}) {{")
        for child in node.get("body") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{'  ' * indent}}}")
    elif step == "for":
        _guard_frame_neutral_loop(node.get("body"))
        bind = _ident(node.get("bind"), "loop binding")
        out.append(f"{'  ' * indent}for (const {bind} of {_expr(node['iterable'], ctx)}) {{")
        for child in node.get("body") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{'  ' * indent}}}")
    elif step == "break":
        out.append(f"{'  ' * indent}break")
    elif step == "continue":
        out.append(f"{'  ' * indent}continue")
    elif step == "let_pattern":
        value = _expr(node.get("value"), ctx)
        keyword = "let" if node.get("mutable") else "const"
        names = [_ident(n, "binding") for n in node.get("names") or []]
        if node.get("pattern") == "record":
            names = [
                f"{_prop_key(raw, 'binding field')}: {name}" if raw != name else name
                for raw, name in zip(node.get("names") or [], names)
            ]
            out.append(f"{'  ' * indent}{keyword} {{ {', '.join(names)} }} = {value}")
        else:
            rest = node.get("rest")
            parts = ", ".join(names + ([f"...{_ident(rest, 'binding')}"] if rest else []))
            out.append(f"{'  ' * indent}{keyword} [{parts}] = {value}")
    elif step == "expr":
        out.append(f"{'  ' * indent}{_asi_safe(_expr(node['expr'], ctx))}")
    elif step == "assert":
        # `expect(x).toBeTruthy()` and a bare `throw` both discard the operand
        # values the emitter already has. An in-file `test` almost always
        # asserts a comparison, so lower equality to vitest's own matcher
        # (which prints a diff) and put both sides in the thrown message
        # otherwise. Mirrors _emit_assert in the python backend.
        expr = node["expr"]
        pad = "  " * indent
        equality = expr.get("kind") == "bin" and expr.get("op") in (
            "==", "===", "!=", "!==")
        if test_mode and equality:
            # Must go through `revlEq`, not vitest's `toStrictEqual`: revl's
            # `==` is IEEE on Float, so `NaN == NaN` is false, while
            # toStrictEqual uses Object.is and calls them equal. An assertion
            # has to use the language's equality or it is testing the wrong
            # thing. The rendered source and both values go in the message,
            # which is what the matcher's diff was buying us.
            left = _expr(expr["left"], ctx)
            right = _expr(expr["right"], ctx)
            want = "false" if expr["op"] in ("!=", "!==") else "true"
            source = node.get("source") or f"{left} {expr['op']} {right}"
            shown = json.dumps(_assert_head(node, source))
            # item 143: the assert temporaries carry a `$` sigil — not in revl's
            # identifier alphabet — so `const $revl_l = <left>` can never read a
            # user binding named `l`/`r` before its own TDZ ends (the same
            # collision-proof convention as `$revl_match_N`). A plain `l`/`r`
            # collided with a `let r = …` in scope: `const l = r, r = …` read the
            # block's own not-yet-initialised `r` (ReferenceError, finding #39).
            out.append(f"{pad}{{ const $revl_l = {left}, $revl_r = {right};")
            out.append(f"{pad}  expect(revlEq($revl_l, $revl_r), {shown} + "
                       f'"\\n  left  = " + revlShow($revl_l) + '
                       f'"\\n  right = " + revlShow($revl_r)).toBe({want}) }}')
        elif expr.get("kind") == "bin" and expr.get("op") in (
                "==", "===", "!=", "!==", "<", ">", "<=", ">="):
            op = _TS_V3_BIN_OPS[expr["op"]]
            left = _expr(expr["left"], ctx)
            right = _expr(expr["right"], ctx)
            source = node.get("source") or f"{left} {op} {right}"
            shown = json.dumps(_assert_head(node, source))
            condition = f"$revl_l {op} $revl_r"
            if expr.get("operands") == "Str" and op in ("<", ">", "<=", ">="):
                # the same code-point order `_expr` gives a `Str` comparison
                # anywhere else; a bare `$revl_l < $revl_r` here would be
                # UTF-16 code-unit order (see the `revlStrCmp` route in `_expr`)
                condition = f"revlStrCmp($revl_l, $revl_r) {op} 0"
            if equality:
                condition = "revlEq($revl_l, $revl_r)"
                if expr["op"] in ("!=", "!=="):
                    condition = f"!{condition}"
            values = ('"\\n  left  = " + revlShow($revl_l) + '
                      '"\\n  right = " + revlShow($revl_r)')
            # item 143: `$`-sigil temporaries can't collide with a user binding.
            out.append(f"{pad}{{ const $revl_l = {left}, $revl_r = {right};")
            if test_mode:
                # an ordering in a test body keeps the truthy matcher, with the
                # source position, the failed `&&` operand and both values as
                # the matcher's message (issue #3513)
                message = f"{shown} + {values}"
                out.append(f"{pad}  expect({condition}, {message}).toBeTruthy() }}")
            else:
                out.append(f"{pad}  if (!({condition})) throw new Error("
                           f"{shown} + {values}) }}")
        else:
            rendered = _expr(expr, ctx)
            shown = json.dumps(_assert_head(node, node.get("source") or rendered))
            if test_mode:
                out.append(f"{pad}expect({rendered}, {shown}).toBeTruthy()")
            else:
                out.append(f"{pad}if (!({rendered})) throw new Error({shown})")
    else:
        raise EmitError(f"unsupported fn statement step {step!r}")


_TS_INT_ARITH = {
    "div_trunc": "revlDivTrunc",
    "div_floor": "revlDivFloor",
    "div_euclid": "revlDivEuclid",
    "mod": "revlMod",
}

# The total forms (docs/arithmetic.md): same quotient, Err(reason) at zero.
_TS_CHECKED_DIV = {
    "checked_div_trunc": "revlCheckedDivTrunc",
    "checked_div_floor": "revlCheckedDivFloor",
    "checked_div_euclid": "revlCheckedDivEuclid",
    "checked_mod": "revlCheckedMod",
}

# The total arithmetic forms (docs/arithmetic.md): BigInt is arbitrary
# precision, so the value is exact and only the i64 bound check decides
# between Ok and Err("revl: Int overflow").
_TS_CHECKED_ARITH = {
    "checked_add": "revlCheckedAdd",
    "checked_sub": "revlCheckedSub",
    "checked_mul": "revlCheckedMul",
}

# The receiver type a builtin reached through `?.` has: an `optcall` IR node
# carries no `recv` tag (unlike a `builtin` node, which lowering annotates for
# exactly this reason), so the one lowering that dispatches on it — `to_int`,
# whose Int32 row widens and whose Str row parses — decides at run time.
_TS_RECV_VIA_OPT = "?"

# The name the `?.` payload is bound to. `$` cannot start a revl identifier, so
# it cannot collide with a user binding; the same prefix the match temporaries
# use.
_TS_OPT_BIND = "$revl_opt"

# Int is 64-bit two's complement and overflow traps (docs/arithmetic.md).
# BigInt is arbitrary precision, so this tier imposes the bound the way python
# does — the message is the one every bounded tier raises, so one guarantee
# does not read as six different bugs.
_REVL_I64_HELPER = """const REVL_I64_MIN = -(2n ** 63n)
const REVL_I64_MAX = 2n ** 63n - 1n
function revlI64(v: bigint): bigint {
  if (BigInt.asIntN(64, v) !== v) throw new RangeError('revl: Int overflow')
  return v
}"""

# issue #2904: the temp an inline Int bound test assigns. `$` is not in revl's
# identifier alphabet, so no user name can collide (the `$revl_match_N` rule).
_TS_I64_TMP = "$revl_i64"


def _bounded_i64(operation: str, ctx: "_Ctx") -> str:
    """Impose the Int bound on `operation`, a bigint `+ - *` or unary `-`.

    In a body that declares the temp (`ctx.i64_tmp`) the test is inline: the
    operation is assigned to the temp once, and `BigInt.asIntN(64, t) === t`
    holds exactly when t is in [-2^63, 2^63 - 1], so an in-range result costs
    no helper call and an out-of-range one still raises through `revlI64`.
    Everywhere else (an arrow body, a match arm, a component body) the call
    stays. A nested site completes its own assignment before the enclosing one
    assigns, and nothing runs between an assignment and its two reads, so the
    one temp serves every depth and an operand with an effect runs once.

    Measured on the issue's game loop (node 25): the comparison form inline
    saved about 4%, the asIntN form inline about 53% of the CPU time; a
    module-level temp instead made it 46% slower.
    """
    if not ctx.i64_tmp:
        return f"revlI64({operation})"
    t = _TS_I64_TMP
    return f"(BigInt.asIntN(64, {t} = {operation}) === {t} ? {t} : revlI64({t}))"


def _declare_i64_tmp(body: list[str]) -> list[str]:
    """`body` (a function's statement lines) with the inline-bound temp
    declared first when any line assigns it (issue #2904)."""
    marker = f"BigInt.asIntN(64, {_TS_I64_TMP} = "
    if any(marker in line for line in body):
        return [f"    let {_TS_I64_TMP} = 0n", *body]
    return body


# issue #2147: a verbatim `@ts` body's result is coerced to the extern's
# DECLARED return type — the result-side mirror of the argument-side seam
# conversion (#1566, `decodeAs` in bridge.ts, by the declared type as here, so
# the two sides of one boundary cannot disagree). A JS body that
# computes `Math.floor(...)` yields a `number`, the declared `Int` is a
# `bigint` on this tier (TYPE_MAP), and JS refuses to mix the two: the emitted
# function was annotated `bigint` and returned a `number`, so the lie surfaced
# only at the first use, inside the language's own helpers, as `Cannot mix
# BigInt and other types`. Nothing at the boundary says which numbers are
# `Int`s, so the fix follows the declared type, exactly as the seam does.
# A value that is not an integer number is passed through unchanged, for the
# caller to refuse loudly.
_REVL_TO_BIGINT_HELPER = """function revlToBigInt(v: unknown): bigint {
  if (typeof v === 'bigint') return v
  if (typeof v === 'number' && Number.isInteger(v)) return BigInt(v)
  return v as bigint // not an integer: leave it for the caller to refuse loudly
}"""

# Int32 is a `number`; the bound is imposed the same way, at 32 bits. The
# double holds every i32 sum/product exactly, so only the range check is needed
# (docs/arithmetic.md).
_REVL_I32_HELPER = """const REVL_I32_MIN = -(2 ** 31)
const REVL_I32_MAX = 2 ** 31 - 1
function revlI32(v: number): number {
  if (v < REVL_I32_MIN || v > REVL_I32_MAX) throw new RangeError('revl: Int32 overflow')
  return v
}"""

# The named integer operations (docs/arithmetic.md), on bigint. BigInt `/`
# already truncates toward zero, so `div_trunc` is native here; `%` on bigint
# already takes the dividend's sign, which is what the truncated remainder
# means. Only `div_floor`, `div_euclid` and `mod` are built.
#
# The divisor is guarded so a zero divisor throws rather than yielding a value:
# integer division has none at zero, and the checker has declared `Int`.
# `revlI64` re-imposes the bound because the one overflowing quotient,
# `-(2n ** 63n) / -1n`, is exactly the value that leaves the range.
_REVL_INT_ARITH_HELPER = """function revlNonZero(b: bigint): bigint {
  if (b === 0n) throw new Error('revl: division by zero')
  return b
}
function revlDivTrunc(a: bigint, b: bigint): bigint {
  return revlI64(a / revlNonZero(b))
}
function revlDivFloor(a: bigint, b: bigint): bigint {
  const d = revlNonZero(b)
  const q = a / d
  return a % d !== 0n && (a < 0n) !== (d < 0n) ? revlI64(q - 1n) : revlI64(q)
}
function revlDivEuclid(a: bigint, b: bigint): bigint {
  const d = revlNonZero(b)
  const q = a / d
  if (a % d >= 0n) return revlI64(q)
  return d > 0n ? revlI64(q - 1n) : revlI64(q + 1n)
}
function revlMod(a: bigint, b: bigint): bigint {
  const m = revlNonZero(b) < 0n ? -b : b
  return ((a % m) + m) % m
}
// The total forms (docs/arithmetic.md): the same quotient as the faulting
// helpers, but a zero divisor yields Err(reason) instead of throwing — `fail`
// is refused in a pure fn, so the error travels as a value. The shape is the
// one the `adt` node renders for a built-in Result: `{ kind, value }`.
function revlCheckedDivTrunc(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  if (b === 0n) return { kind: "Err", value: 'revl: division by zero' }
  if (a === REVL_I64_MIN && b === -1n) return { kind: "Err", value: 'revl: Int overflow' }
  return { kind: "Ok", value: revlI64(a / b) }
}
function revlCheckedDivFloor(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  if (b === 0n) return { kind: "Err", value: 'revl: division by zero' }
  if (a === REVL_I64_MIN && b === -1n) return { kind: "Err", value: 'revl: Int overflow' }
  const q = a / b
  return a % b !== 0n && (a < 0n) !== (b < 0n)
    ? { kind: "Ok", value: revlI64(q - 1n) }
    : { kind: "Ok", value: revlI64(q) }
}
function revlCheckedDivEuclid(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  if (b === 0n) return { kind: "Err", value: 'revl: division by zero' }
  if (a === REVL_I64_MIN && b === -1n) return { kind: "Err", value: 'revl: Int overflow' }
  const q = a / b
  if (a % b >= 0n) return { kind: "Ok", value: revlI64(q) }
  return b > 0n ? { kind: "Ok", value: revlI64(q - 1n) } : { kind: "Ok", value: revlI64(q + 1n) }
}
function revlCheckedMod(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  if (b === 0n) return { kind: "Err", value: 'revl: division by zero' }
  const m = b < 0n ? -b : b
  return { kind: "Ok", value: ((a % m) + m) % m }
}"""

# The total arithmetic forms (docs/arithmetic.md): BigInt computes the exact
# value, so an i64 bound check on the result is the whole overflow test.
_REVL_CHECKED_ARITH_HELPER = """function revlCheckedAdd(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  const r = a + b
  if (r < REVL_I64_MIN || r > REVL_I64_MAX) return { kind: "Err", value: 'revl: Int overflow' }
  return { kind: "Ok", value: r }
}
function revlCheckedSub(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  const r = a - b
  if (r < REVL_I64_MIN || r > REVL_I64_MAX) return { kind: "Err", value: 'revl: Int overflow' }
  return { kind: "Ok", value: r }
}
function revlCheckedMul(a: bigint, b: bigint): { kind: "Ok"; value: bigint } | { kind: "Err"; value: string } {
  const r = a * b
  if (r < REVL_I64_MIN || r > REVL_I64_MAX) return { kind: "Err", value: 'revl: Int overflow' }
  return { kind: "Ok", value: r }
}"""


def _uses_int_arith(node) -> bool:
    """Does anything in this IR call a named integer division or modulo?
    The total division (`checked_*`) forms count too: they route through the
    same helpers' tier (and need `revlI64` for the one overflowing quotient)."""
    if isinstance(node, dict):
        if node.get("method") in _TS_INT_ARITH or node.get("method") in _TS_CHECKED_DIV:
            return True
        return any(_uses_int_arith(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_int_arith(v) for v in node)
    return False


def _uses_checked_arith(node) -> bool:
    """Does this IR call one of the total `+`/`-`/`*` forms? They need only
    the i64 bound constants (`_REVL_I64_HELPER`), not the division helpers."""
    if isinstance(node, dict):
        if node.get("method") in _TS_CHECKED_ARITH:
            return True
        return any(_uses_checked_arith(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_checked_arith(v) for v in node)
    return False


def _uses_bounded_int(node) -> bool:
    """Does this IR do Int `+`, `-` or `*`? The bound check travels with the
    module only where it is needed, matching the python backend."""
    if isinstance(node, dict):
        if (node.get("kind") == "bin" and node.get("op") in ("+", "-", "*")
                and node.get("operands") == "Int"):
            return True
        if (node.get("kind") == "un" and node.get("op") == "-"
                and node.get("operands") == "Int"):
            return True
        return any(_uses_bounded_int(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_bounded_int(v) for v in node)
    return False


# `JSON.stringify` THROWS on a BigInt ("Do not know how to serialize a
# BigInt"), and the assert diagnostics render both operand values — so on this
# tier a failing assertion over `Int` would have reported a TypeError from the
# reporter instead of the values that disagreed. This renders revl values
# directly: a bigint as its digits (no `n`, matching every other tier's
# rendering of the same number), and NaN/Infinity as themselves rather than as
# the `null` JSON.stringify turns them into.
_REVL_SHOW_HELPER = """function revlShow(v: unknown): string {
  if (typeof v === 'bigint') return v.toString()
  if (typeof v === 'number') return String(v)
  if (Array.isArray(v)) return '[' + v.map(revlShow).join(', ') + ']'
  if (v !== null && typeof v === 'object') {
    const o = v as Record<string, unknown>
    return '{' + Object.keys(o).map((k) => JSON.stringify(k) + ': ' + revlShow(o[k])).join(', ') + '}'
  }
  return JSON.stringify(v) ?? String(v)
}"""


_TS_ROUTER_SRC = """// item 167: the emitted realization of a routed require (item 162's `routes`
// IR), mirroring src/revl/run.py::_Router. A component that
// `requires <k> in realms("w1"…"wN") strategy(...)` provides <k> once
// downstream (G2) while fanning each call out across the worker realms. The
// proxy holds no worker handle — it re-resolves the live per-realm handle on
// every call (`ctx.root.isolate(k, realmLabel(w, k)).reflect.get(k)`, nullish for
// a non-ACTIVE provider), so a withdrawn worker drops out and its calls go to
// the survivors (reactive failover).
function revlRouter(
  ctx: Context,
  key: string,
  realms: string[],
  strategy?: string,
): any {
  const root = ctx.root
  const strat = strategy ?? 'round_robin'
  let cursor = 0
  const served: Record<string, number> = {}
  for (const r of realms) served[r] = 0
  const handle = (realm: string): any =>
    (root as any).isolate(key, realmLabel(realm, key)).reflect.get(key)
  const live = (): Array<[string, any]> =>
    realms.map((r) => [r, handle(r)] as [string, any]).filter(([, h]) => h != null)
  const select = (): any => {
    const l = live()
    if (l.length === 0) {
      throw new Error(
        `revl: router for ${JSON.stringify(key)} has no live worker: all ` +
          `${realms.length} realm(s) (${realms.join(', ')}) have withdrawn`,
      )
    }
    let chosen: [string, any] | undefined
    if (strat === 'least_loaded') {
      // route to the live realm served fewest; ties keep declaration order
      chosen = l.reduce((a, b) => (served[b[0]] < served[a[0]] ? b : a))
    } else {
      // round_robin — next live realm in declaration order
      const n = realms.length
      for (let off = 0; off < n; off++) {
        const cand = realms[(cursor + off) % n]
        const m = l.find(([rlm]) => rlm === cand)
        if (m) {
          cursor = (cursor + off + 1) % n
          chosen = m
          break
        }
      }
    }
    served[chosen![0]]++
    return chosen![1]
  }
  return new Proxy(
    {},
    {
      get(_t, method) {
        if (typeof method !== 'string') return undefined
        return (...args: any[]) => (select() as any)[method](...args)
      },
    },
  )
}"""


def _ts_extern_needs_int_coercion(ext: dict) -> bool:
    """issue #2147: does this extern's verbatim `@ts` body cross the RESULT
    boundary as `Int`?

    The tier's `Int` is a `bigint` (TYPE_MAP) while a verbatim JS body
    naturally yields a `number` — `Math.floor(...)` above all. Nothing at the
    boundary says which numbers are `Int`s, so the coercion follows the
    DECLARED return type, exactly as the seam does (#1566). `Int` is the only
    declared type for which that is needed: `Int32` and `Float` are already a
    `number`, `Bool`/`Str`/`Bytes` are the JS values a body naturally returns,
    and `Unit` yields nothing to convert. One predicate, shared by the wrapper
    and by the helper's own emission gate, so the two cannot disagree — a
    helper emitted for a module with no wrapper is a `noUnusedLocals` error
    under `tsc`.
    """
    bodies = ext.get("bodies") or {}
    # a `@ts ref` extern emits a lazy import thunk: no body, nothing to coerce
    if "ts" not in bodies:
        return False
    # an empty body produces no value; the emitter already says so in place
    if not (bodies.get("ts") or "").strip():
        return False
    return _ts_v3_type(ext.get("returns")) == "bigint"


def _ts_extern_body_lines(body: str, coerce_int: bool, is_async: bool,
                          where: str = "") -> list[str]:
    """The verbatim `@ts` body, spliced at the extern's own indentation.

    `body` is already dedented and its own `return` statements are its own —
    that is the whole point of a verbatim body, so the coercion cannot be a
    rewrite of them. issue #2147 wraps the body in an immediately-invoked
    ARROW instead: the body keeps its shape and its returns, and
    `revlToBigInt` coerces whatever they produced. An arrow, not a function
    expression, so the body's `this`, `arguments` and `new.target` still refer
    to the extern the author is writing — the wrapper is invisible to it.
    `async` is applied only on the async extern path, where the body may
    `await`; the `await` that follows resolves it before the coercion.

    The shared scanner (#3130) refuses a body JavaScript reads as unbalanced
    and splits it on newlines only, so a comment cannot leave the function.
    """
    body_lines, check_host_body = _host_body_scanner()
    check_host_body("ts", body, where=where, error=EmitError)
    lines = body_lines(body)
    if not coerce_int:
        return ["  " + line for line in lines]
    kw = "async " if is_async else ""
    head = "  return revlToBigInt(" + ("await " if is_async else "") + f"({kw}() => {{"
    return [head, *["    " + line for line in lines], "  })())"]


def _revl_helpers(ir: dict) -> list[str]:
    """The helper functions this document actually needs, in dependency order.

    Emitting them unconditionally would leave dead functions in every module;
    scanning is cheap and keeps the output honest about what it uses. `revlI64`
    comes first because the named integer operations call it.
    """
    out: list[str] = []
    # `revlIndexOf` compares List elements with `revlEq` (see the helper), so
    # the equality helper has to be in scope wherever that one is emitted, even
    # in a document that never writes `==`. The condition is deliberately
    # `_uses_str_methods` and not "does this document call `indexOf`":
    # `revlIndexOf` is part of `_REVL_STR_HELPER`, which is emitted as a UNIT
    # for any of `len`/`length`/`slice`/`charAt`/`charCodeAt`/`indexOf`, so a
    # document that only reads a `.length()` still gets the `revlIndexOf` body
    # and the `revlEq` reference inside it. Gating on the call rather than on
    # the emission left `revlEq` undefined in exactly those modules, which
    # `tsc` rejects.
    if _uses_equality(ir) or _uses_str_methods(ir):
        out.extend([_REVL_EQ_HELPER, ""])
    if _uses_assert(ir):
        out.extend([_REVL_SHOW_HELPER, ""])
    if _uses_bounded_int(ir) or _uses_int_arith(ir) or _uses_checked_arith(ir):
        out.extend([_REVL_I64_HELPER, ""])
    # issue #2147: the result-side coercion of a verbatim `@ts` body declared
    # `Int`. Gated by the same predicate the wrapper itself uses.
    if any(_ts_extern_needs_int_coercion(e) for e in ir.get("externs") or []):
        out.extend([_REVL_TO_BIGINT_HELPER, ""])
    if _uses_bounded_int32(ir):
        out.extend([_REVL_I32_HELPER, ""])
    if _uses_int_arith(ir):
        out.extend([_REVL_INT_ARITH_HELPER, ""])
    if _uses_checked_arith(ir):
        out.extend([_REVL_CHECKED_ARITH_HELPER, ""])
    if _uses_str_methods(ir):
        out.extend([_REVL_STR_HELPER, ""])
    if _uses_index_from(ir):
        out.extend([_REVL_INDEX_FROM_HELPER, ""])
    if _uses_split(ir):
        out.extend([_REVL_SPLIT_HELPER, ""])
    if _uses_str_cmp(ir):
        out.extend([_REVL_STR_CMP_HELPER, ""])
    if _uses_parse_int(ir):
        out.extend([_REVL_PARSE_INT_HELPER, ""])
    if _uses_opt_to_int(ir):
        out.extend([_REVL_OPT_TO_INT_HELPER, ""])
    if _uses_index(ir):
        out.extend([_REVL_INDEX_HELPER, ""])
    if _uses_map_index(ir):
        out.extend([_REVL_MAP_INDEX_HELPER, ""])
    return out


# A negative List index FAULTS on every tier (#549, docs/stdlib-2.0.md §index):
# `xs[-1]` reads `undefined` in JS, so guard it here to throw the way go/rust/
# java panic and python raises. A non-negative index reads as `xs[i]` always
# did (an out-of-range positive index is a separate, unfixed divergence).
#: A read at or past the end is a FAULT on every tier, and this helper is
#: where ts joins them: `xs[i]` in JavaScript answers `undefined` for an index
#: past the end, which is a value, not a fault. Measured on `[1, 2, 3][7]`,
#: python raised `IndexError`, go and rust panicked, java threw
#: `ArrayIndexOutOfBoundsException` — and ts read `undefined` while wasm read
#: `0`. Issue #938 closed the half a static bound can see (a literal index into
#: a `List` whose length the checker knows is now a compile error); this closes
#: the half that is a runtime property by construction — `xs[i]`, `xs[f()]`,
#: or any index into a list the checker cannot size.
_LIST_OOB_MSG = "revl: list index out of range"
_REVL_INDEX_HELPER = """function revlIndex<T>(xs: T[], i: number): T {
  if (i < 0) { throw new Error("revl: negative list index") }
  if (i >= xs.length) { throw new Error("%s") }
  return xs[i]
}""" % _LIST_OOB_MSG

# A `Map` subscript reads by key and a MISS faults, on every tier (issue #957):
# `m[k]` is the partial form and `m.lookup(k)` the total one, the same split
# docs/stdlib-2.0.md §index pins for the List. `Map.get` answers `undefined` on
# a miss, which is exactly the silent wrong value this issue exists to remove,
# so the read is guarded here. The reason is spelled identically on all five
# tiers, the way `revl: Int overflow` already is.
_MAP_MISS_MSG = "revl: map index: no entry for key"
_REVL_MAP_INDEX_HELPER = """function revlMapIndex<K, V>(m: Map<K, V>, k: K): V {
  if (!m.has(k)) { throw new Error("%s") }
  return m.get(k) as V
}""" % _MAP_MISS_MSG


def _uses_index(node) -> bool:
    """Does this IR read a List subscript `xs[i]` (routed through `revlIndex`)?
    A string-LITERAL key is a host/`Any` property read, not a List subscript,
    so it does not pull the helper in. Neither does a `Map` subscript (issue
    #957): it routes through `revlMapIndex` instead, and an emitted helper
    nothing calls is a `noUnusedLocals` error, not dead weight."""
    if isinstance(node, dict):
        if node.get("kind") == "index" and node.get("key_type") is None:
            idx = node.get("index")
            if not (isinstance(idx, dict) and idx.get("kind") == "lit"
                    and isinstance(idx.get("value"), str)):
                return True
        return any(_uses_index(v) for v in node.values())
    if isinstance(node, list):
        return any(_uses_index(v) for v in node)
    return False


def _uses_map_index(node) -> bool:
    """Does this IR read a `Map` subscript `m[k]` (issue #957)? The frontend
    marks the node with the map's declared `key_type`; nothing else carries it."""
    if isinstance(node, dict):
        if node.get("kind") == "index" and node.get("key_type") is not None:
            return True
        return any(_uses_map_index(v) for v in node.values())
    if isinstance(node, list):
        return any(_uses_map_index(v) for v in node)
    return False


def _uses_index_from(node) -> bool:
    """Does this IR call `indexOf(v, from)`, the two-argument form routed
    through `revlIndexFrom` (issue #3512)? Only then is the helper emitted, so
    every other module keeps its helper preamble byte for byte."""
    if isinstance(node, dict):
        if (node.get("kind") in ("builtin", "optcall")
                and node.get("method") == "indexOf"
                and len(node.get("args") or []) == 2):
            return True
        return any(_uses_index_from(v) for v in node.values())
    if isinstance(node, list):
        return any(_uses_index_from(v) for v in node)
    return False


def _uses_split(node) -> bool:
    """Does this IR call `Str.split` — the only builtin routed through
    `revlSplit` (the empty-separator code-point path, #549)?"""
    if isinstance(node, dict):
        if node.get("kind") in ("builtin", "optcall") and node.get("method") == "split":
            return True
        return any(_uses_split(v) for v in node.values())
    if isinstance(node, list):
        return any(_uses_split(v) for v in node)
    return False


def _uses_bounded_int32(node) -> bool:
    """Does this IR need `revlI32` — Int32 `+`/`-`/`*`, an Int32 negation, or a
    `to_int32` narrowing? Emitted only where used, like the i64 bound."""
    if isinstance(node, dict):
        if (node.get("kind") == "bin" and node.get("op") in ("+", "-", "*")
                and node.get("operands") == "Int32"):
            return True
        if (node.get("kind") == "un" and node.get("op") == "-"
                and node.get("operands") == "Int32"):
            return True
        if node.get("kind") in ("builtin", "optcall") and node.get("method") == "to_int32":
            return True
        return any(_uses_bounded_int32(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_bounded_int32(v) for v in node)
    return False


def _uses_assert(node) -> bool:
    """Does this IR carry an `assert` step? Only those render values."""
    if isinstance(node, dict):
        if node.get("step") == "assert":
            return True
        return any(_uses_assert(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_assert(v) for v in node)
    return False


_TS_EQUALITY_OPS = ("==", "===", "!=", "!==")


def _plain_primitive_literal(node: object) -> bool:
    """A Str, Int or Bool literal that renders as itself (issue #2901).

    A literal carrying a `widen` marker renders as a conversion (`Number(3n)`,
    see #2715), and a Float or `None` literal is not one of the three kinds, so
    none of those qualify.
    """
    if not isinstance(node, dict) or node.get("kind") != "lit" or "widen" in node:
        return False
    return isinstance(node.get("value"), (str, int))


def _ts_literal_kind(node: dict) -> str:
    """`Str`, `Bool` or `Int` for a `_plain_primitive_literal` node."""
    value = node["value"]
    if isinstance(value, bool):
        return "Bool"
    return "Str" if isinstance(value, str) else "Int"


_TS_INT_ARITH_OPS = ("+", "-", "*", "%")


def _ts_known_primitive(node: dict, kind: str) -> bool:
    """Whether the IR shows `node` has exactly the primitive type `kind`.

    Only an Int literal is at risk: an Int operand is a bigint, but an
    operand the checker lets meet an Int literal can be a JS `number` with no
    `widen` marker on it (`m["a"] == 3` for a `Map[Str, Float]`, an
    `Opt[Float]` against `3`), and `number === bigint` is a TS2367 error. So
    an Int literal needs an operand whose Int type the IR states: another
    Int literal, `+ - * %` or a negation annotated `operands: "Int"`, or a Map
    index whose `value_type` is `Int`. A Map index is held to its
    `value_type` for every kind, and a List index (which carries none) never
    qualifies.

    A Str or Bool literal accepts any other operand: no widening reaches
    `Str` or `Bool`, so every operand the checker admits against one is a JS
    string or boolean, or that or `undefined` for an `Opt`, all of which
    overlap the literal's type.
    """
    if _plain_primitive_literal(node):
        return _ts_literal_kind(node) == kind
    node_kind = node.get("kind")
    if node_kind == "index":
        return node.get("value_type") == kind
    if kind != "Int":
        return True
    if node_kind == "bin":
        return node.get("op") in _TS_INT_ARITH_OPS and node.get("operands") == "Int"
    if node_kind == "un":
        return node.get("op") == "-" and node.get("operands") == "Int"
    return False


def _ts_strict_equality(node: dict) -> bool:
    """Whether this `==`/`!=` may be written with `===`/`!==` (issue #2901).

    `revlEq` opens with `a === b` and answers false for any other pair where
    either side is not an object. A Str, Int or Bool literal is a JS string,
    bigint or boolean, never an object, so with one on either side the call
    and the bare operator give the same answer for every value of the other
    operand. The Int literal is a bigint like every other Int on this tier.

    The operator is also typechecked, so it is written only where the other
    operand is known to have the literal's type (`_ts_known_primitive`). An
    operand carrying a `widen` marker, a mixed Int/Float or Int32/Int
    comparison (#2715), keeps `revlEq`.
    """
    left, right = node["left"], node["right"]
    if any(isinstance(side, dict) and "widen" in side for side in (left, right)):
        return False
    if _plain_primitive_literal(left):
        return _ts_known_primitive(right, _ts_literal_kind(left))
    if _plain_primitive_literal(right):
        return _ts_known_primitive(left, _ts_literal_kind(right))
    return False


_TS_LITERAL_TYPES = {str: "string", bool: "boolean", int: "bigint"}


def _ts_widened_literal(node: object, text: str) -> str:
    """A literal operand of a strict equality, typed as its primitive (#2901).

    tsc gives `const k = 4n` the literal type `4n`, and narrows a `boolean`
    to `false` inside `if (!b)`, so a bare `k === 5n` or `b === true` there
    is a TS2367 "no overlap" error. `(5n as bigint)` widens the literal back
    to the type the revl checker gave it, which needs no knowledge of the
    other operand's binding.
    """
    if not _plain_primitive_literal(node):
        return text
    return f"({text} as {_TS_LITERAL_TYPES[type(node['value'])]})"

# Structural equality, matching python's `==` on dicts/lists and java's
# `Objects.equals`. Key order is irrelevant (as in python), arrays and objects
# never compare equal to each other, and NaN/-0 fall through to `===` so they
# behave exactly as they do on the reference tier.
#
# `Int` is a bigint, and `===` is already the right comparison for one: it is
# value equality between bigints (`1n === 1n`) and never conflates one with a
# `number` (`1n === 1` is false), so an `Int` and a `Float` do not compare
# equal by accident. Nested bigints reach the same leaf through the recursion.
_REVL_EQ_HELPER = """function revlEq(a: unknown, b: unknown): boolean {
  if (a === b) return true
  if (typeof a !== 'object' || typeof b !== 'object' || a === null || b === null) {
    return false
  }
  const arrA = Array.isArray(a), arrB = Array.isArray(b)
  if (arrA !== arrB) return false
  if (arrA && arrB) {
    const xs = a as unknown[], ys = b as unknown[]
    return xs.length === ys.length && xs.every((x, i) => revlEq(x, ys[i]))
  }
  if (a instanceof Map && b instanceof Map) {
    // revl equality is structural and order-independent (syntax-2.0 §3.4);
    // for maps that means same key set, equal value under every key.
    if (a.size !== b.size) return false
    for (const [k, v] of a.entries()) {
      if (!b.has(k) || !revlEq(v, b.get(k))) return false
    }
    return true
  }
  const ka = Object.keys(a as object), kb = Object.keys(b as object)
  if (ka.length !== kb.length) return false
  return ka.every((k) => Object.prototype.hasOwnProperty.call(b, k)
    && revlEq((a as Record<string, unknown>)[k], (b as Record<string, unknown>)[k]))
}"""


# A `Str` is a sequence of Unicode code points (docs/strings.md); a JS string
# is UTF-16, so its `.length`/`.charAt`/`.charCodeAt`/`.slice`/`.indexOf` count
# and index in code units — 2 for one astral char. These helpers reinterpret a
# string through its code points (`Array.from` iterates by code point) while
# leaving List/Bytes receivers on their native element operations, so
# `"😀".length()` is 1 and `charCodeAt(0)` is the scalar 128512, not a
# surrogate. The runtime dispatch is on `typeof x === "string"`.
#
# `revlSlice` is *overloaded* rather than one union signature: the frontend
# statically knows the receiver kind (Str/List/Bytes) and spells it into the
# emitted signatures (fn params, config fields, service interfaces), so TS
# resolves each call site to `string` / `T[]` / `Uint8Array` and a method
# chained on the result — `rest.slice(10, len).split(" ")`,
# `parts.slice(1, n).join(" ")`, `xs.slice(0, 2).push(v)` — typechecks. One
# union return `string | T[]` made every such chain a `tsc` error (FR-7: the
# TS tier emitted code its own compiler rejected). The `unknown` overload
# keeps a receiver whose kind genuinely cannot be pinned (an untyped/`any`
# position — previously the union signature still accepted it) compiling to
# the union rather than failing overload resolution, and the last signature
# is the implementation: it keeps the runtime dispatch for that same case,
# where lying with a cast would be worse than admitting the union.
#
# `revlCps` is the decode, and it is MEMOISED (item 435(c), issue #2313). Every
# helper below measures or indexes a string's code points. Decoded per call, the
# idiomatic index scan `while (i < s.length()) { ... s.charAt(i) ... }` costs
# O(n) per helper call and O(n^2) per scan.
#
# It returns an indexable view of the code points: the string ITSELF when no
# UTF-16 unit is a surrogate (0xD800..0xDFFF), because then every unit is one
# code point and `length`, `[i]` and `slice` on the string already answer in
# code points; otherwise the `Array.from` decomposition, which keeps a lone
# surrogate as its own element exactly as before. So a BMP-only string never
# allocates an array, and an astral string is decoded once.
#
# Long strings (64 UTF-16 units or more) go through an 8-slot cache with
# least-recently-used eviction. Strings shorter than that are decided again on
# every call, which costs about as much as a cache lookup, and they never take a
# slot: a loop that reads `"<".charAt(0)` or a short separator each pass cannot
# evict the string it scans. The two-slot cache this replaces lost the scanned
# string to two such literals and went quadratic (#2313). With eight slots a
# loop body can read up to eight long strings round-robin and every read after
# the first hits; a loop that cycles through more than eight distinct long
# strings misses on every read, which is the pre-memo cost and no worse.
# A slot is keyed by the string's contents, because strings are values: equal
# contents mean equal code points. `===` on strings checks the pointer first,
# so the hot case, the same string handed back every iteration, is cheap. But
# `===` on two DISTINCT strings of the same length compares them from the
# start until they differ, so a lookup of one of two near-equal long strings
# (a long common prefix, then a difference: the `common_prefix` shape) against
# a slot holding the other cost O(prefix), and a scan reading both was
# quadratic again (#2321). A JS string has no identity to key on and V8 hashes
# only a bounded prefix of a long one, so the lookup first compares a cheap
# fingerprint of the string (its length and three code units, first, middle
# and last) held beside each slot, and runs the content `===` only for a slot
# whose fingerprint matches. The fingerprint can only reject: a hit still needs
# `===`, so the semantics are exactly those of the content key. The fingerprint
# is one packed number, not the tuple (length, first, middle, last), so
# a match does not mean the sampled units agree: different samples can pack to
# the same number (for length 100, units 65, 65, 65 and units 66, 34, 65 both
# give 3043645). What gets past the fingerprint is therefore any pair with the
# same packed number, whether or not the sampled units are equal, plus
# equal-content strings that are distinct objects: both still compare by
# content on a lookup, the cost this helper had before, and a collision costs
# one content compare and nothing else. The cache retains at most eight strings
# and their arrays for the module's lifetime, and an array is never handed to a
# mutating caller (`slice` copies). `revlIndexOf` deliberately stays on its own
# `Array.from`: its argument is a fresh substring per call.
#
# `revlCharAt`/`revlCharCodeAt` THROW for an index outside `0 <= i < length()`
# (docs/stdlib-2.0.md §Str.codepoint_at). `revlCharAt` used to hand back `""`,
# which is a perfectly good `Str`, so a walk one index too far read a character
# that is not there and finished with a wrong answer while py, go and rust
# faulted on the same input. `slice`-then-guard is still the total form.
_REVL_STR_HELPER = """const revlCpsN = 8
const revlCpsK: (string | undefined)[] = new Array<string | undefined>(revlCpsN).fill(undefined)
const revlCpsV: (string | string[])[] = new Array<string | string[]>(revlCpsN).fill("")
const revlCpsF: number[] = new Array<number>(revlCpsN).fill(0)
function revlCpsDecode(s: string): string | string[] {
  for (let i = 0; i < s.length; i++) {
    const u = s.charCodeAt(i)
    if (u >= 0xD800 && u <= 0xDFFF) return Array.from(s)
  }
  return s
}
function revlCpsFp(s: string): number {
  const m = s.length - 1
  return (((Math.imul(s.length, 31) + s.charCodeAt(0)) * 31 + s.charCodeAt(m >> 1)) * 31 + s.charCodeAt(m)) | 0
}
function revlCps(s: string): string | string[] {
  if (s.length < 64) return revlCpsDecode(s)
  const f = revlCpsFp(s)
  let k = 0
  while (k < revlCpsN && (revlCpsF[k] !== f || revlCpsK[k] !== s)) k++
  const v = k < revlCpsN ? revlCpsV[k] : revlCpsDecode(s)
  if (k === revlCpsN) k--
  for (; k > 0; k--) { revlCpsK[k] = revlCpsK[k - 1]; revlCpsV[k] = revlCpsV[k - 1]; revlCpsF[k] = revlCpsF[k - 1] }
  revlCpsK[0] = s; revlCpsV[0] = v; revlCpsF[0] = f
  return v
}
function revlLen(x: string | ArrayLike<unknown>): bigint {
  return BigInt(typeof x === "string" ? revlCps(x).length : x.length)
}
function revlSlice(x: string, a: bigint, b: bigint): string
function revlSlice(x: Uint8Array, a: bigint, b: bigint): Uint8Array
function revlSlice<T>(x: T[], a: bigint, b: bigint): T[]
function revlSlice(x: unknown, a: bigint, b: bigint): string | Uint8Array | unknown[]
function revlSlice(x: unknown, a: bigint, b: bigint): string | Uint8Array | unknown[] {
  const i = Number(a), j = Number(b)
  if (typeof x !== "string") return (x as Uint8Array | unknown[]).slice(i, j)
  const v = revlCps(x)
  return typeof v === "string" ? v.slice(i, j) : v.slice(i, j).join("")
}
function revlCharAt(s: string, i: bigint): string {
  const c = revlCps(s)[Number(i)]
  if (c === undefined) { throw new RangeError("revl: Str index out of range") }
  return c
}
function revlCharCodeAt(s: string, i: bigint): bigint {
  const c = revlCps(s)[Number(i)]
  if (c === undefined) { throw new RangeError("revl: Str index out of range") }
  return BigInt(c.codePointAt(0) as number)
}
function revlIndexOf(x: string | unknown[], v: unknown): bigint {
  if (typeof x === "string") {
    const at = x.indexOf(v as string)
    return BigInt(at < 0 ? -1 : Array.from(x.slice(0, at)).length)
  }
  for (let i = 0; i < x.length; i++) { if (revlEq(x[i], v)) return BigInt(i) }
  return -1n
}"""

# `indexOf(v, from)` (issue #3512): `from` clamps into [0, length]. A Str
# receiver answers in code points: with no surrogate in the text the UTF-16
# search is already a code-point one; otherwise `from` is turned into a UTF-16
# offset and the hit back into code points. A List receiver walks from `from`
# with `revlEq`. It sits beside `_REVL_STR_HELPER` (`revlCps`, and `revlEq`
# through it), which any `indexOf` call pulls in.
_REVL_INDEX_FROM_HELPER = """function revlIndexFrom(x: string | unknown[], v: unknown, from: bigint): bigint {
  if (typeof x !== "string") {
    const k = from < 0n ? 0 : from > BigInt(x.length) ? x.length : Number(from)
    for (let i = k; i < x.length; i++) { if (revlEq(x[i], v)) return BigInt(i) }
    return -1n
  }
  const c = revlCps(x)
  const k = from < 0n ? 0 : from > BigInt(c.length) ? c.length : Number(from)
  if (typeof c === "string") return BigInt(x.indexOf(v as string, k))
  const off = c.slice(0, k).join("").length
  const at = x.indexOf(v as string, off)
  return BigInt(at < 0 ? -1 : k + Array.from(x.slice(off, at)).length)
}"""

_STR_METHOD_NAMES = {"length", "slice", "charAt", "charCodeAt", "codepoint_at",
                     "indexOf"}


# Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): total on the ASCII digits
# with an optional leading `-`, `undefined` (the tier's Opt None) otherwise.
# The regex gates before BigInt so a bad spelling never throws; the range
# check then enforces the i64 bound, because `BigInt` is unbounded.
# docs/stdlib-2.0.md §split: `"abc".split("")` is the 1-char strings and an
# empty separator splits by CODE POINT, so an astral scalar is ONE piece.
# `String.prototype.split("")` walks UTF-16 code units (two for a surrogate
# pair) — the #549 divergence — so the empty-sep case goes through
# `Array.from`, which iterates Unicode scalars exactly as py `list(s)`, go
# `utf8.DecodeRuneInString` and the wasm helper do.
_REVL_SPLIT_HELPER = """function revlSplit(s: string, sep: string): string[] {
  return sep === "" ? Array.from(s) : s.split(sep)
}"""


# `Str` ordering, in the one unit revl counts strings in: CODE POINTS
# (docs/strings.md). Every comparison a `<`/`<=`/`>`/`>=` makes on a `Str`
# goes through here, and so does the `Map.keys()` sort — the two places this
# tier used to fall back on JS `<`, which is UTF-16 CODE UNIT order.
#
# The two orders agree for every pair below U+FFFF and disagree at exactly the
# BMP/supplementary boundary: an astral scalar's first UTF-16 unit is a high
# surrogate in D800..DBFF, which sorts BELOW U+E000..U+FFFF, so `"￿"` and
# `"\u{10000}"` come out in the wrong relative order. `Array.from` iterates
# Unicode scalars (the same walk `revlCps`, `revlSplit` and go's
# `DecodeRuneInString` do), and the scalars are compared as NUMBERS —
# comparing the one-scalar strings with `<` would reintroduce the same
# code-unit comparison one level down, which is the bug the old inline
# `Map.keys()` comparator had.
_REVL_STR_CMP_HELPER = """function revlStrCmp(a: string, b: string): number {
  const A = Array.from(a), B = Array.from(b)
  const n = Math.min(A.length, B.length)
  for (let i = 0; i < n; i++) {
    const x = A[i].codePointAt(0) as number, y = B[i].codePointAt(0) as number
    if (x !== y) return x < y ? -1 : 1
  }
  return A.length === B.length ? 0 : (A.length < B.length ? -1 : 1)
}"""


def _uses_str_cmp(node) -> bool:
    """Does this IR order two `Str` values — a relational `bin` the frontend
    marked `operands: "Str"`, or a `Map.keys()` (whose result is in ascending
    canonical Str order, docs/stdlib-2.0.md §Map)?"""
    if isinstance(node, dict):
        if (node.get("kind") == "bin" and node.get("operands") == "Str"
                and node.get("op") in ("<", ">", "<=", ">=")):
            return True
        if node.get("kind") in ("builtin", "optcall") and node.get("method") == "keys":
            return True
        return any(_uses_str_cmp(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_str_cmp(v) for v in node)
    return False


_REVL_PARSE_INT_HELPER = """function revlParseInt(s: string): bigint | undefined {
  if (!/^-?\\d+$/.test(s)) return undefined
  const n = BigInt(s)
  if (n < -9223372036854775808n || n > 9223372036854775807n) return undefined
  return n
}"""


_REVL_OPT_TO_INT_HELPER = """function revlOptToInt(v: string | number): bigint | undefined {
  return typeof v === "string" ? revlParseInt(v) : BigInt(v)
}"""


def _uses_parse_int(node) -> bool:
    """Does this IR call `Str.to_int` (the parse form, not the Int32 widen)?
    Only that form needs `revlParseInt`; the widen lowers to bare `BigInt`.

    An `optcall` counts whichever row it is: its node carries no `recv`, so the
    two are told apart at run time by `revlOptToInt`, which calls this helper."""
    if isinstance(node, dict):
        if (node.get("kind") == "builtin" and node.get("method") == "to_int"
                and node.get("recv") == "Str"):
            return True
        if node.get("kind") == "optcall" and node.get("method") == "to_int":
            return True
        return any(_uses_parse_int(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_parse_int(v) for v in node)
    return False


def _uses_opt_to_int(node) -> bool:
    """A `to_int` reached through `?.`, which needs the payload-dispatching
    wrapper beside `revlParseInt`."""
    if isinstance(node, dict):
        if node.get("kind") == "optcall" and node.get("method") == "to_int":
            return True
        return any(_uses_opt_to_int(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_opt_to_int(v) for v in node)
    return False


def _uses_str_methods(node) -> bool:
    """Does this IR call one of the code-point string helpers — a `length`
    field-read (`len`) or a `length`/`slice`/`charAt`/`charCodeAt`/`indexOf`
    builtin? These share a receiver with List/Bytes, so the helper dispatches
    at runtime; it is emitted only where one of these forms appears."""
    if isinstance(node, dict):
        if node.get("kind") == "len":
            return True
        # item 104: a component-position sized `.length` stays a `field` node
        # marked `sized_length` and emits `revlLen(...)`, so the helper must be
        # emitted for it too (else `revlLen` is undefined at runtime).
        if node.get("kind") == "field" and node.get("sized_length"):
            return True
        if (node.get("kind") in ("builtin", "optcall")
                and node.get("method") in _STR_METHOD_NAMES):
            return True
        return any(_uses_str_methods(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_str_methods(v) for v in node)
    return False


def _uses_equality(node) -> bool:
    """Equality appears both in expressions and in `assert` steps; both are
    `bin` nodes, so one scan covers the helper's use in either position."""
    """Does anything in this IR compare with `==`/`!=`?

    Emitting the helper unconditionally would leave a dead function in every
    module, which `tsc` is entitled to complain about; scanning is cheap and
    keeps the output honest about what it needs.
    """
    if isinstance(node, dict):
        if node.get("kind") == "bin" and node.get("op") in _TS_EQUALITY_OPS:
            return True
        return any(_uses_equality(v) for v in node.values())
    if isinstance(node, (list, tuple)):
        return any(_uses_equality(v) for v in node)
    return False


def _emit_ts_types(types: dict) -> list[str]:
    lines: list[str] = []
    for name, spec in types.items():
        name = _ident(name, "type name")
        if spec.get("kind") == "record":
            lines.append(f"export interface {name} {{")
            for field, ftype in (spec.get("fields") or {}).items():
                lines.append(f"  {_prop_key(field, 'record field')}: {_ts_v3_type(ftype)}")
            lines.append("}")
        else:
            cases = spec.get("cases") or []
            lines.append(f"export type {name} =")
            for index, case in enumerate(cases):
                cname = _ident(case.get("name"), "case name")
                if case.get("payload") is None:
                    member = f"{{ kind: {_string(cname)} }}"
                else:
                    member = f"{{ kind: {_string(cname)}; value: {_ts_v3_type(case['payload'])} }}"
                lines.append(("  | " if index else "  ") + member)
            lines.append("")
            for case in cases:
                cname = _ident(case.get("name"), "case name")
                # issue #1910: the case name is also the name of a MODULE-SCOPE
                # constructor binding, so a case named after a JS global
                # (`Date`) would shadow that global in every `@ts` body of this
                # module. Escape the BINDING only — `cname` stays the tag.
                fname = _ident(case.get("name"), "case name", JS_GLOBAL_RESERVED)
                payload = case.get("payload")
                if payload is None:
                    lines.append(f"export function {fname}(): {name} {{")
                    lines.append(f"  return {{ kind: {_string(cname)} }}")
                else:
                    lines.append(f"export function {fname}(value: {_ts_v3_type(payload)}): {name} {{")
                    lines.append(f"  return {{ kind: {_string(cname)}, value }}")
                lines.append("}")
                lines.append("")
        lines.append("")
    return lines


def _emit_ts_functions(functions: list, types: dict, externs: list) -> list[str]:
    ctx = _Ctx(types, functions, externs)
    lines: list[str] = []
    for fn in functions:
        raw_name = fn.get("name")
        if (fn.get("public") and isinstance(raw_name, str)
                and _collides_with_module_name(raw_name)):
            raise EmitError(
                f"pub fn {raw_name!r} is spelled like a JS global or an emitted "
                f"ts helper, which the module reads bare; a host calls a pub fn "
                f"by its source name, so the emitter cannot rename it: give it "
                f"another name (issue #3127)")
        name = _ident(raw_name, "function name")
        params = ", ".join(
            f"{_ident(p.get('name'), 'parameter name')}: {_ts_v3_type(p.get('type'))}"
            for p in fn.get("params") or []
        )
        returns = _ts_v3_type(fn.get("returns"))
        # issue #273: type this body's `let xs = []` bindings before rendering
        # it, from the declared signature and the body's own writes.
        empty_lists = _v3_empty_list_types(
            fn.get("body"), fn.get("params"), fn.get("returns"))
        # a phase-2 async-colored fn (docs/design/async-extern.md §3) emits as
        # `async function …: Promise<T>`, and its body is rendered in an async
        # context so every call to an async callable is awaited (see `_expr`).
        # The color was decided by the frontend fixed point and stamped on the
        # IR entry — the emitter only reads `.get("async")`, mirroring the
        # extern signature form at _emit_ts_externs.
        if fn.get("async"):
            # item 92: a parameter declared `(…) -> Async[T]` is an async value
            # local — a call through it returns a Promise and is awaited.
            async_locals = {
                _ident(p.get("name"), "parameter name")
                for p in fn.get("params") or []
                if _is_async_fn_type(p.get("type"))
            }
            fn_ctx = ctx.with_scope(ctx.component_scope, in_async=True,
                                    async_locals=async_locals,
                                    empty_list_types=empty_lists, i64_tmp=True)
            lines.append(
                f"export async function {name}({params}): Promise<{returns}> {{")
        else:
            fn_ctx = ctx.with_scope(ctx.component_scope,
                                    empty_list_types=empty_lists, i64_tmp=True)
            lines.append(f"export function {name}({params}): {returns} {{")
        if not fn.get("body"):
            lines.append("  // (empty body)")
        else:
            body: list[str] = []
            for stmt in fn["body"]:
                _v3_stmt(stmt, fn_ctx, body, 2, test_mode=False)
            lines.extend(_declare_i64_tmp(body))
        lines.append("}")
        lines.append("")
    return lines


def _emit_ts_ref_runtime() -> list[str]:
    """item 396 option B: the module-level ref machinery. `_revl_ref_path` joins
    a root the RUNNER provides at run time (`globalThis.__REVL_REF_ROOT__`, set
    from the spec `run_ts` writes) with the recorded root-relative path — so the
    emitted text carries no machine-specific path. `_revl_require` loads a
    synchronous ESM graph for a sync ref (node's require(esm) support)."""
    return [
        "const _REVL_REFS = new Map<string, any>()",
        "const _revl_require = _revl_createRequire(import.meta.url)",
        "function _revl_ref_path(rel: string): string {",
        "  const root = (globalThis as any).__REVL_REF_ROOT__",
        "  if (root === undefined)",
        "    throw new Error('revl: no host-ref root set; the runner must set "
        "globalThis.__REVL_REF_ROOT__ (item 396 option B)')",
        "  return _revl_pathmod.resolve(root, rel)",
        "}",
        # item 410: a stdlib-origin ref resolves against a SECOND runner-provided
        # root (the install tree), never the user root. No fallback in either
        # direction: a stdlib-kind thunk with no stdlib root set fails loudly
        # naming the missing knob, and a user thunk never reads this global. The
        # two globals ARE the two trust domains, and the emitted text stays
        # machine-independent.
        "function _revl_ref_path_stdlib(rel: string): string {",
        "  const root = (globalThis as any).__REVL_STDLIB_REF_ROOT__",
        "  if (root === undefined)",
        "    throw new Error('revl: no stdlib host-ref root set; the runner must "
        "set globalThis.__REVL_STDLIB_REF_ROOT__ (item 410 two-root scheme)')",
        "  return _revl_pathmod.resolve(root, rel)",
        "}",
        "",
    ]


def _emit_ts_ref_thunk(name: str, params_decl: str, arg_names: str,
                       returns: str, ext: dict, ref: dict) -> list[str]:
    """The lazy import thunk for a `@ts ref` extern. Sync goes through
    `createRequire` (a synchronous ESM load); async through a dynamic `import()`.
    The colour assertion mirrors py's where the tier allows: a declared-SYNC ref
    whose resolved symbol is an async function (`constructor.name ===
    'AsyncFunction'`) is refused at first call. The async direction cannot be
    asserted structurally (an ordinary function may legitimately return a
    promise), so it stays awaited-by-name — loud-wrong at worst, never silent.
    The `constructor.name` check has the same evasion the py `iscoroutinefunction`
    check has (a wrapper/callable-instance can hide the async shape); stated, not
    claimed away (design re-review #3)."""
    rel = ref["path"]
    symbol = _ident(ref["symbol"], "ref symbol")
    where = f"{rel}#{symbol}"
    is_async = bool(ext.get("async"))
    # item 421 F6: the ORIGIN end of a declared marking. `taint.py` strips the
    # `Secret[...]` qualifier before lowering, leaving `secret_return` as the
    # only record that this extern's return is confidential (the counterpart of
    # `params[i]["secret"]`). Registering the value where it enters the value
    # world is what covers a composition the receiver-end marking misses.
    def _mark(expr: str) -> str:
        return f"host.secretResult({expr})" if ext.get("secret_return") else expr

    # item 410: a stdlib-origin ref (`"root": "stdlib"`) resolves against the
    # install root (`_revl_ref_path_stdlib`); a user ref against the user root
    # (`_revl_ref_path`, unchanged). Kind-dispatched, no cross-domain fallback.
    path_fn = ("_revl_ref_path_stdlib" if ref.get("root") == "stdlib"
               else "_revl_ref_path")
    lines: list[str] = []
    if is_async:
        lines.append(
            f"export async function {name}({params_decl}): Promise<{returns}> {{")
        lines.append(f"  let _f = _REVL_REFS.get({_string(name)})")
        lines.append("  if (_f === undefined) {")
        lines.append(f"    const _m = await import("
                     f"_revl_pathToFileURL({path_fn}({_string(rel)})).href)")
        lines.append(f"    _f = _m[{_string(symbol)}]")
        lines.append(f"    if (typeof _f !== 'function') throw new Error("
                     f"{_string(f'revl extern `{name}`: {where} is not a function')})")
        lines.append(f"    _REVL_REFS.set({_string(name)}, _f)")
        lines.append("  }")
        lines.append(f"  return await {_mark(f'_f({arg_names})')}")
        lines.append("}")
    else:
        lines.append(f"export function {name}({params_decl}): {returns} {{")
        lines.append(f"  let _f = _REVL_REFS.get({_string(name)})")
        lines.append("  if (_f === undefined) {")
        lines.append(f"    const _m = _revl_require({path_fn}({_string(rel)}))")
        lines.append(f"    _f = _m[{_string(symbol)}]")
        lines.append(f"    if (typeof _f !== 'function') throw new Error("
                     f"{_string(f'revl extern `{name}`: {where} is not a function')})")
        lines.append("    if (_f.constructor && _f.constructor.name === 'AsyncFunction')")
        lines.append(f"      throw new Error({_string(f'revl extern `{name}` is declared sync but {where} is an async function; declare the extern async or ref a sync symbol')})")
        lines.append(f"    _REVL_REFS.set({_string(name)}, _f)")
        lines.append("  }")
        lines.append(f"  return {_mark(f'_f({arg_names})')}")
        lines.append("}")
    lines.append("")
    return lines


def _ts_extern_config_scaffold() -> list[str]:
    """Module-level config seam for document-global config externs (item 378,
    Stage 5). Mirrors the py tier's `_REVL_EXTERN_CONFIG` map + fail-loud
    `_revl_extern_config` helper (backends/python/emit.py `_emit_externs`): a
    mutable module-global config map, keyed by extern name, that a composition
    driver fills at plug time, and a lookup that THROWS, naming the extern,
    when a required (non-defaulted) field is absent, instead of handing the body
    an empty object that fails late with an opaque `undefined`. A defaults-only
    extern still resolves to its defaults driver-free. Emitted only when a
    config extern is present, so a no-config program is byte-identical.
    """
    return [
        "export const _REVL_EXTERN_CONFIG: "
        "Record<string, Record<string, unknown>> = {};",
        "",
        "function _revlExternConfig(",
        "  name: string, required: string[], "
        "defaults: Record<string, unknown>,",
        "): Record<string, unknown> {",
        "  const cfg = _REVL_EXTERN_CONFIG[name];",
        "  if (cfg === undefined) {",
        "    if (required.length > 0) {",
        "      throw new Error(",
        '        "config extern `" + name + "` called before plug-time " +',
        '        "configuration was installed (required config: " +',
        '        required.join(", ") + "); configure it through the run " +',
        "        \"driver's config seam\",",
        "      );",
        "    }",
        "    return { ...defaults };",
        "  }",
        "  const missing = required.filter((f) => !(f in cfg));",
        "  if (missing.length > 0) {",
        "    throw new Error(",
        '      "config extern `" + name + "` called before plug-time " +',
        '      "configuration was installed (missing required config: " +',
        '      missing.join(", ") + ")",',
        "    );",
        "  }",
        "  return { ...defaults, ...cfg };",
        "}",
        "",
    ]


def _ts_secret_scaffold(externs: list) -> list[str]:
    """Module-level bound-secret seam (item 256, issue #1936), the ts mirror of
    the py tier's `_REVL_SECRETS` map and fail-loud `_revl_secret` helper
    (backends/python/emit.py `_emit_externs`). The runner
    (placement_runner.ts) resolves each name in `_REVL_SECRET_NAMES` once at
    plug, from `REVL_SECRET_<NAME>`, and installs the value into the map before
    any component loads. A bound extern body reads the key as its first local.
    The helper names the secret but never its value, and there is no default.
    Emitted only when some extern carries a bound secret, so a secret-free
    program is byte-identical."""
    names: list[str] = []
    for ext in externs:
        for sname in ext.get("secrets") or []:
            if sname not in names:
                names.append(sname)
    return [
        "export const _REVL_SECRET_NAMES: string[] = "
        f"{json.dumps(names)};",
        "",
        "export const _REVL_SECRETS: Record<string, string> = {};",
        "",
        "function _revlSecret(name: string): string {",
        "  const value = _REVL_SECRETS[name];",
        "  if (value === undefined) {",
        "    throw new Error(",
        '      "capability-bound secret `" + name + "` was not " +',
        '      "installed before its extern body ran; the run driver " +',
        '      "has not resolved it (item 256). No default exists " +',
        '      "for a secret.",',
        "    );",
        "  }",
        "  return value;",
        "}",
        "",
    ]


def _ts_secret_binds(ext: dict) -> list[str]:
    """The `const <name> = _revlSecret("<name>");` first body locals of a bound
    extern, one per secret it receives (item 256, the py tier's injection). A
    component or service method body never gets one, so the name resolves only
    inside the bound body. Empty for an extern with no bound secret."""
    return [f"const {_ident(sname, 'secret name')} = _revlSecret({json.dumps(sname)});"
            for sname in ext.get("secrets") or []]


def _ts_extern_config_bind(ext: dict) -> str:
    """The `const _revl_config = ...` first-body line for a config extern, or
    None. Passes the required (non-defaulted) field names and the resolved
    defaults from the schema to the fail-loud helper, mirroring the py bind."""
    schema = ext.get("config")
    if not schema:
        return None
    name = ext.get("name")
    required = [f["name"] for f in schema if f.get("default") is None]
    defaults = {f["name"]: f["default"] for f in schema
                if f.get("default") is not None}
    return (f"const _revl_config = _revlExternConfig("
            f"{json.dumps(name)}, {json.dumps(required)}, "
            f"{json.dumps(defaults)});")


# issue #278: a verbatim `@ts` extern body has no sanctioned door to an
# install-tree host module, and the architect decision is Option 1 — no door by
# design. The ts runtime contract (#295) ships the emitted module to PLAIN NODE
# (ESM), where CommonJS `require` is not defined and there is no resolution root
# for a relative (`../x.ts`) or bare (`foo`) specifier. `createRequire` is the
# synthesized-loader form of the same reach. The ONE specifier a bare
# `require("node:...")` could still name is a node builtin, and THAT case is
# #295's runtime gate's to report (it fails loudly under plain node with
# "require is not defined") — so it is deliberately left untouched here and NOT
# diagnosed. Every other reach is named at EMIT time, which turns the gap into a
# COMPILE diagnostic (distinguishable from a genuine runtime module-resolution
# error) and points at the two sanctioned alternatives: a `= @ts ref` extern
# (#396 option B, a jailed/pinned reach) or `process.getBuiltinModule` (#382).
#
# The scan is textual on the author's verbatim body, but only after `//` and
# `/* */` COMMENTS are scrubbed (`_strip_ts_comments`): a body that names
# `createRequire` or `require(...)` in a comment to say it is NOT using it (the
# ts-host-body conformance case does exactly this) is not a reach. `require` is
# matched only as a bare call (a negative lookbehind keeps `createRequire(`,
# `foo.require(` and the emitter's own `_revl_require` from matching the
# `require` arm); the `createRequire` arm catches the synthesized loader
# whatever it is later called. `require("node:module")`'s own `createRequire`
# symbol import is emitter text, never a user body, so it is never scanned.
_TS_REQUIRE_CALL_RE = re.compile(
    r"(?<![A-Za-z0-9_$.])require\s*\(\s*(['\"`])(.*?)\1", re.DOTALL)
# `createRequire` is normally reached as a member (`...module").createRequire(`),
# so a leading `.` is NOT excluded here — only an identifier run, which would
# make it part of a longer name rather than the loader symbol.
_TS_CREATE_REQUIRE_RE = re.compile(r"(?<![A-Za-z0-9_$])createRequire\b")


def _strip_ts_comments(body: str) -> str:
    """Blank `//` line and `/* */` block comments out of a verbatim @ts body.

    String and template literals are preserved intact (so a `require("<spec>")`
    specifier is still extractable, and a `//` inside a URL string is not read
    as a comment); comment bytes become spaces so the token scan cannot mistake
    a mention-in-a-comment for a real install-tree reach."""
    out: list[str] = []
    i, n = 0, len(body)
    quote: str | None = None  # active string delimiter: ' " or `
    while i < n:
        c = body[i]
        if quote is not None:
            out.append(c)
            if c == "\\" and i + 1 < n:      # keep escaped char with its slash
                out.append(body[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in "'\"`":
            quote = c
            out.append(c)
            i += 1
            continue
        if c == "/" and i + 1 < n and body[i + 1] == "/":
            while i < n and body[i] != "\n":  # to end of line
                out.append(" ")
                i += 1
            continue
        if c == "/" and i + 1 < n and body[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n and not (body[i] == "*" and i + 1 < n
                                 and body[i + 1] == "/"):
                out.append("\n" if body[i] == "\n" else " ")
                i += 1
            if i < n:                          # consume the closing `*/`
                out.append("  ")
                i += 2
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _reject_install_tree_reach(name: str, body: str) -> None:
    """Refuse a verbatim `@ts` body that reaches an install-tree host module.

    Fires on `require("<spec>")` where `<spec>` is not a `node:` builtin, and on
    any `createRequire`. A `node:`-prefixed `require` is left entirely to #295's
    runtime gate (issue #278, Option 1 — no install-tree door by design).
    Comments are scrubbed first, so a token named only in a comment is not a
    reach."""
    body = _strip_ts_comments(body)
    def _door(spec: str) -> EmitError:
        return EmitError(
            f"a verbatim @ts body (extern `{name}`) cannot load an install-tree "
            f"host module `{spec}`; declare a `= @ts ref` extern (#396 option B) "
            f"for a jailed, pinned reach, or use "
            f'process.getBuiltinModule("node:…") for a node builtin (#382) '
            f"(issue #278: no install-tree door by design)"
        )
    for match in _TS_REQUIRE_CALL_RE.finditer(body):
        spec = match.group(2)
        if spec.startswith("node:"):
            # #295's runtime-gate case: a bare `require("node:...")` emits, then
            # fails loudly under plain node. Not this diagnostic's to claim.
            continue
        raise _door(spec)
    if _TS_CREATE_REQUIRE_RE.search(body):
        raise _door("createRequire")


def _ui_transaction_facts(ir: dict) -> tuple[set, dict]:
    """Issue #1369 (item 522 slice 3): the computer-use externs of the
    document, by name, and the provide methods that run in a call scope, as
    `{(component, key, method): "ui_transaction" | "call_scope"}`.

    The same derivation as backends/python/emit.py's `_crossing_facts`, from
    `revl.ui_transaction`, the module `revl erase-report` prints the static
    run from, so the unit this tier settles is the unit the report describes
    and the unit py settles. A method that crosses a computer-use verb is its
    UI transaction unit; one that only reaches such an extern gets a scope
    that never settles. FAIL-CLOSED: without the frontend, a document that
    declares a computer-use capability is refused rather than emitted with no
    unit. A document with none gets `(set(), {})` and is emitted
    byte-identically."""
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


def _calls_any(node: Any, names: set) -> bool:
    """Whether *node* (any IR subtree) calls one of *names*."""
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in names:
            return True
        return any(_calls_any(value, names) for value in node.values())
    if isinstance(node, list):
        return any(_calls_any(item, names) for item in node)
    return False


def _called_names(node: Any, out: set) -> None:
    """Collect into *out* every function name *node* (any IR subtree) calls.

    Both call spellings the IR carries: a v3 first-class call
    (``{"kind": "call", "callee": {"kind": "var", "name": ...}}``) and the
    component-position ``{"kind": "fn", "name": ...}`` node.
    """
    if isinstance(node, dict):
        if node.get("kind") == "fn" and isinstance(node.get("name"), str):
            out.add(node["name"])
        if node.get("kind") == "call":
            callee = node.get("callee")
            if (isinstance(callee, dict) and callee.get("kind") == "var"
                    and isinstance(callee.get("name"), str)):
                out.add(callee["name"])
        for value in node.values():
            _called_names(value, out)
    elif isinstance(node, list):
        for item in node:
            _called_names(item, out)


def _reached_extern_names(ir: dict) -> set:
    """The externs the document's (already selected) `tests` can reach.

    A test body reaches an extern directly, or through a module-level pure fn
    it calls (transitively), or through a component a `lifecycle test` loads.
    Used by the ts TEST runner only (issue #3454): an extern no selected test
    reaches must not refuse the whole module on this tier, the way the py tier
    runs it. Anything outside that reach keeps the strict refusal.
    """
    externs = {ext.get("name") for ext in ir.get("externs") or []}
    functions = {fn.get("name"): fn.get("body")
                 for fn in ir.get("functions") or []}
    components = {comp.get("name"): comp for comp in ir.get("components") or []}
    frontier: list = []
    for test in ir.get("tests") or []:
        frontier.append(test.get("body"))
        for step in test.get("body") or []:
            if isinstance(step, dict) and step.get("step") == "load":
                component = components.get(step.get("component"))
                if component is not None:
                    frontier.append(component.get("body"))
    reached: set = set()
    expanded: set = set()
    while frontier:
        node = frontier.pop()
        called: set = set()
        _called_names(node, called)
        for name in called:
            if name in externs:
                reached.add(name)
            elif name in functions and name not in expanded:
                expanded.add(name)
                frontier.append(functions[name])
    return reached


def _ts_unreached_extern_stub(ext: dict, name: str, params: str,
                              returns: str) -> list[str]:
    """The emitted stand-in for an extern with no `@ts` body that no selected
    test reaches (issue #3454): a function that throws the same refusal the
    emitter would have raised, so the name resolves in the module and any
    call that does reach it fails loudly at run time instead of silently."""
    bodies = ext.get("bodies") or {}
    refs = ext.get("refs") or {}
    available = ", ".join(sorted(set(bodies) | set(refs))) or "none"
    message = (f"extern `{ext.get('name') or name}` has no @ts body — not "
               f"portable to this backend (available: {available})")
    throw = f'  throw new Error({_string(message)})'
    if ext.get("async"):
        return [f"export async function {name}({params}): Promise<{returns}> {{",
                throw, "}", ""]
    return [f"export function {name}({params}): {returns} {{",
            throw, "}", ""]


def _ui_crossing_wrapper(ext: dict, name: str, impl: str, params: str,
                         arg_list: str, returns: str) -> list[str]:
    """The exported wrapper of a computer-use extern (issue #1369): the ts
    analog of py's `@declared_crossing`. It runs the host body through
    `uiCrossing`, which notes the crossing in the current call scope and
    registers the extern's DECLARED `compensate` itself, wherever the call is
    written and even when it throws. The slot runs with no variables in scope
    (lower refuses one that names a parameter), so it is a closed thunk."""
    comp = ext.get("compensate")
    if comp is None:
        thunk, crossing, method = "null", _crossing_literal("", "", [], ""), ""
    else:
        method = _call_method_name(comp)
        ctx = _Ctx({}, [], [])
        thunk = f"() => {_expr(comp, ctx)}"
        crossing = _crossing_literal(method, method, [], ext.get("name") or name)
    label = _string(ext.get("name") or name)
    if ext.get("async"):
        return [
            f"export async function {name}({params}): Promise<{returns}> {{",
            f"  return uiCrossingAsync({label}, () => {impl}({arg_list}), {thunk}, "
            f"{crossing}, {_string(method)})",
            "}",
            "",
        ]
    return [
        f"export function {name}({params}): {returns} {{",
        f"  return uiCrossing({label}, () => {impl}({arg_list}), {thunk}, "
        f"{crossing}, {_string(method)})",
        "}",
        "",
    ]


# The one sentence a WAL header claims; byte-identical to src/revl/wal.py
# WAL_GUARANTEE (pinned by tests/test_ts_crash_recovery.py).
_TS_WAL_GUARANTEE = (
    "the WAL records each committed effect's step identity, boundary "
    "classification and inverse DESCRIPTOR (not its closure). On restart, "
    "recovery runs the reconstructible boundary inverses newest-first (LIFO); "
    "in-process inverses are moot (their captured memory died with the "
    "process) and closure-only boundary inverses are reported as residue, "
    "never silently claimed to have run."
)

# REVL_WAL record mode: the durable WAL sink, the ts mirror of the go sink
# (backends/go/emit.py `revlWAL`). It opens `$REVL_WAL` at module load and
# writes the shared JSON Lines schema src/revl/wal.py reads. Every record is
# fsynced before it returns; a failed open, write or fsync throws, so the run
# stops (module load fails before any component boots for the header). Only
# REVL_WAL_ALLOW_UNSYNCED=1 lets a failed fsync through, and it marks the log.
_TS_WAL_PREAMBLE = """// ---- durable write-ahead log (REVL_WAL, docs/crash-recovery.md) ----
const _revlFs: any = (process as any).getBuiltinModule('node:fs')

function revlWalCut(fd: number, start: number): void {
  // drop a record whose write or fsync failed, then make the cut durable;
  // best effort, the caller throws either way
  if (start < 0) return
  try { _revlFs.ftruncateSync(fd, start) } catch { return }
  try { _revlFs.fsyncSync(fd) } catch { /* the run is stopping */ }
}

function revlWalWrite(w: any, rec: Record<string, unknown>): void {
  const line = JSON.stringify(rec) + String.fromCharCode(10)
  let start = -1
  try { start = _revlFs.fstatSync(w.fd).size } catch { start = -1 }
  try {
    _revlFs.writeSync(w.fd, line)
  } catch (error) {
    revlWalCut(w.fd, start)
    throw new Error('revl: write-ahead log write failed: ' + String(error))
  }
  try {
    _revlFs.fsyncSync(w.fd)
  } catch (error) {
    if (!w.unsynced) {
      revlWalCut(w.fd, start)
      throw new Error('revl: write-ahead log fsync failed: ' + String(error))
    }
  }
}

function revlWalOpen(): any {
  const path = process.env.REVL_WAL
  if (path === undefined) return null
  const unsynced = process.env.REVL_WAL_ALLOW_UNSYNCED === '1'
  let fd = -1
  try {
    fd = _revlFs.openSync(path, 'w')
  } catch (error) {
    throw new Error('revl: write-ahead log could not be opened: ' + String(error))
  }
  const w = { fd, seq: 0, unsynced }
  const header: Record<string, unknown> = {
    record: 'header', walVersion: 1, generation: 1, guarantee: __GUARANTEE__,
  }
  if (unsynced) {
    console.error('warning: REVL_WAL_ALLOW_UNSYNCED=1 disables the WAL fsync guarantee')
    header.durability = 'unsynced-opt-out'
  }
  revlWalWrite(w, header)
  if (unsynced) revlWalWrite(w, { record: 'durability-opt-out', fromSeq: 0 })
  return w
}

const revlWALSink: any = revlWalOpen()

// journals one host-extern emission BEFORE its body runs, the record the py
// tier writes for the same crossing; returns its seq, or -1 when REVL_WAL is
// unset. A record that cannot be made durable throws, so the body never runs.
function revlRecordEmissionStart(key: string, method: string, service: string): number {
  if (revlWALSink === null) return -1
  const seq = revlWALSink.seq++
  revlWalWrite(revlWALSink, {
    record: 'effect', seq, component: null, stepIndex: null,
    kind: 'emission', label: method === key ? key : key + '.' + method,
    site: null, source: null, origin: {},
    boundary: {
      class: 'emission', referent: 'process-crossing', compensated: false,
      detail: { key, method, service: service === '' ? null : service, args: [] },
    },
    inverse: {
      reconstructible: false,
      reason: 'an emission is a one-way crossing; it has no inverse',
    },
  })
  return seq
}

// settles a journalled emission: `emission-complete`, or `emission-failed`
// (only the error type is kept, as on the go tier) when the body threw
function revlRecordEmissionOutcome(seq: number, outcome: string): void {
  if (revlWALSink === null ? true : seq < 0) return
  const rec: Record<string, unknown> = { record: outcome, seq }
  if (outcome === 'emission-failed') rec.error = { type: 'throw' }
  revlWalWrite(revlWALSink, rec)
}

// the terminal marker: its presence is roll-forward, its absence (a crash) is
// roll-back. The runner calls it only after a clean, residue-free unload.
export function revlRecordActivationComplete(): void {
  if (revlWALSink === null) return
  revlWalWrite(revlWALSink, { record: 'discharge', discharged: [] })
  revlWalWrite(revlWALSink, { record: 'activation-complete', generation: 1, components: [] })
}""".replace("__GUARANTEE__", json.dumps(_TS_WAL_GUARANTEE))

def _ts_journalled_emission(public: str, inner: str, name: str, params: str,
                             arg_list: str, returns: str, is_async: bool,
                             exported: bool) -> list[str]:
    """REVL_WAL record mode: an `extern emission fn` is journalled before its
    body runs (the ts mirror of backends/go/emit.py
    `_emit_v3_go_journalled_emission`). `public` writes the durable start
    record (`revlRecordEmissionStart`, which throws when the record cannot be
    made durable), calls the body under `inner`, then settles the record with
    `emission-complete`, or `emission-failed` when the body throws."""
    kw = "export " if exported else ""
    head = (f"{kw}async function {public}({params}): Promise<{returns}> {{"
            if is_async else f"{kw}function {public}({params}): {returns} {{")
    call = f"{'await ' if is_async else ''}{inner}({arg_list})"
    return [
        head,
        f"  const _revlEm = revlRecordEmissionStart({_string(name)}, {_string(name)}, '')",
        "  let _revlOk = false",
        "  try {",
        f"    const _revlOut = {call}",
        "    _revlOk = true",
        "    revlRecordEmissionOutcome(_revlEm, 'emission-complete')",
        "    return _revlOut",
        "  } finally {",
        "    if (!_revlOk) revlRecordEmissionOutcome(_revlEm, 'emission-failed')",
        "  }",
        "}",
        "",
    ]

def _emit_ts_externs(externs: list, ui_externs: Optional[set] = None,
                     reached: Optional[set] = None,
                     record: bool = False) -> list[str]:
    """Emit the externs. *reached* is the set of extern names the document's
    selected tests can reach (issue #3454); when it is given, an extern with no
    `@ts` body outside that set emits a throwing stub instead of refusing the
    module. ``None`` (every non-test caller) keeps the strict refusal."""
    lines: list[str] = []
    # item 378 Stage 5: emit the config seam once, before the externs, when any
    # extern carries a config schema (byte-identical when none do).
    if any(ext.get("config") for ext in externs):
        lines.extend(_ts_extern_config_scaffold())
    # item 256 / issue #1936: the bound-secret seam, likewise only when used.
    if any(ext.get("secrets") for ext in externs):
        lines.extend(_ts_secret_scaffold(externs))
    for ext in externs:
        name = _ident(ext.get("name"), "extern name")
        params = ", ".join(
            f"{_ident(p.get('name'), 'extern parameter name')}: {_ts_v3_type(p.get('type'))}"
            for p in ext.get("params") or []
        )
        returns = _ts_v3_type(ext.get("returns"))
        arg_list = ", ".join(
            _ident(p.get("name"), "extern parameter name")
            for p in ext.get("params") or [])
        bodies = ext.get("bodies") or {}
        refs = ext.get("refs") or {}
        # item 396 option B: a `@ts ref` extern emits a lazy import thunk.
        if "ts" in refs and "ts" not in bodies:
            arg_names = ", ".join(
                _ident(p.get("name"), "extern parameter name")
                for p in ext.get("params") or [])
            lines.extend(_emit_ts_ref_thunk(name, params, arg_names, returns,
                                            ext, refs["ts"]))
            continue
        if "ts" not in bodies:
            if reached is not None and name not in reached:
                # issue #3454: no selected test reaches this extern, so the ts
                # test runner emits a stub that throws the same refusal if a
                # call ever does reach it, instead of refusing the module.
                lines.extend(_ts_unreached_extern_stub(ext, name, params, returns))
                continue
            raise EmitError(
                f"extern `{name}` has no @ts body — not portable to this backend "
                f"(available: {', '.join(sorted(set(bodies) | set(refs))) or 'none'})"
            )
        # issue #278: name the rule when this verbatim body reaches for an
        # install-tree host module (a non-`node:` require / createRequire). The
        # `@ts ref` path above is the sanctioned door and never reaches here.
        _reject_install_tree_reach(name, bodies["ts"])
        # async extern (roadmap item 80, docs/design/async-extern.md §5): emit
        # an `async function` returning `Promise<T>`; the verbatim @ts body may
        # use `await`. Every admitted call site awaits it (see `_expr`). The
        # signature form mirrors the async service-op interface typing at
        # emit.py:2137/2222.
        # item 378 Stage 5: a config extern binds `_revl_config` as the first
        # body line, mirroring the py bind (backends/python/emit.py). None for a
        # no-config extern, so its body splices byte-identically.
        config_bind = _ts_extern_config_bind(ext)
        # item 421 F6: an extern whose DECLARED return was `Secret[T]` is the
        # origin — where the value enters the value world, the case a
        # receiver-end marking misses (`let t = emit mint(); effect
        # store.insert(t, v)`). `taint.py` strips the qualifier before lowering,
        # so `secret_return` is the only surviving record of it. The verbatim
        # `@ts` body owns its own `return` statements, so it moves into an inner
        # function and the exported name becomes the one-line marking wrapper —
        # every call site is covered without the body being rewritten. Absent
        # unless the author declared it, so every other module is byte-identical.
        secret_return = bool(ext.get("secret_return"))
        # issue #2147: whether this extern's verbatim `@ts` body has to be
        # coerced to its DECLARED return type on the way out (see
        # `_ts_extern_needs_int_coercion`). False for every extern whose
        # declared return is not `Int`, so those modules stay byte-identical.
        coerce_int = _ts_extern_needs_int_coercion(ext)
        # issue #1369: a computer-use extern's exported name is its
        # `uiCrossing` wrapper; everything below renders the implementation it
        # wraps, unexported
        public = name
        if ext.get("name") in (ui_externs or set()):
            public = f"_revl_ui_{name}"
            lines.extend(_ui_crossing_wrapper(ext, name, public, params,
                                              arg_list, returns))
        if record and ext.get("class") == "emission":
            # REVL_WAL record mode: the name every call site reaches writes
            # the durable `effect` start record before the body runs and
            # settles it after (`_ts_journalled_emission`), as the go, rust
            # and java sinks do (docs/crash-recovery.md).
            inner = f"_revl_emission_{name}"
            lines.extend(_ts_journalled_emission(
                public, inner, name, params, arg_list, returns,
                bool(ext.get("async")), public == name))
            public = inner
        impl = f"_revl_secret_{name}" if secret_return else public
        export_kw = "" if secret_return or public != name else "export "
        if ext.get("async"):
            if secret_return:
                lines.append(
                    f"{'export ' if public == name else ''}async function {public}({params}): Promise<{returns}> {{")
                lines.append(f"  return host.secretResult(await {impl}({arg_list}))")
                lines.append("}")
                lines.append("")
            lines.append(
                f"{export_kw}async function {impl}({params}): Promise<{returns}> {{")
            for bind in _ts_secret_binds(ext):
                lines.append("  " + bind)
            if config_bind:
                lines.append("  " + config_bind)
            body = textwrap.dedent(bodies["ts"].strip("\n"))
            if body:
                lines.extend(_ts_extern_body_lines(
                    body, coerce_int, True, f"extern `{ext.get('name')}`"))
            else:
                lines.append("  // (empty @ts body)")
            lines.append("}")
            lines.append("")
            continue
        if secret_return:
            lines.append(f"{'export ' if public == name else ''}function {public}({params}): {returns} {{")
            lines.append(f"  return host.secretResult({impl}({arg_list}))")
            lines.append("}")
            lines.append("")
        lines.append(f"{export_kw}function {impl}({params}): {returns} {{")
        for bind in _ts_secret_binds(ext):
            lines.append("  " + bind)
        if config_bind:
            lines.append("  " + config_bind)
        body = textwrap.dedent(bodies["ts"].strip("\n"))
        if body:
            lines.extend(_ts_extern_body_lines(
                body, coerce_int, False, f"extern `{ext.get('name')}`"))
        else:
            lines.append("  // (empty @ts body)")
        lines.append("}")
        lines.append("")
    return lines


def _emit_ts_tests(tests: list, types: dict, functions: list, externs: list) -> list[str]:
    ctx = _Ctx(types, functions, externs)
    lines: list[str] = []
    for test in tests:
        if test.get("lifecycle"):
            # lifecycle tests are emitted by _emit_ts_lifecycle_tests — their
            # body is a script over a live composition, not pure statements
            continue
        lines.append(f"it({_string(test.get('name'))}, () => {{")
        if not test.get("body"):
            lines.append("  // (empty test body)")
        else:
            # issue #273: a `test` body binds locals too, and its module is
            # typechecked by the same gate.
            test_ctx = ctx.with_scope(
                ctx.component_scope,
                empty_list_types=_v3_empty_list_types(
                    test["body"], None, None), i64_tmp=True)
            body: list[str] = []
            for stmt in test["body"]:
                _v3_stmt(stmt, test_ctx, body, 2, test_mode=True)
            lines.extend(_declare_i64_tmp(body))
        lines.append("})")
        lines.append("")
    return lines


def _emit_ts_lifecycle_tests(tests: list, types: dict, functions: list,
                             externs: list, services: dict,
                             components: list) -> list[str]:
    """`lifecycle test` blocks (syntax-2.0 §7.1) as async vitest cases driving
    a live cordis-ts context (FR-5).

    A lifecycle test is a script over a *live* composition: load components
    into a ``new Context()`` via the runtime's ``plug`` helper, call through
    provision keys (``ctx.<key>`` — the same committed-view access the emitted
    components use), unload them LIFO, and assert the runtime holds nothing.
    ``assert no_residue`` reuses the runtime's R4 introspection
    (``snapshotRuntime``/``assertNoResidue``, backends/typescript/runtime.ts),
    which mirrors the py reference tier's residue check including its R1
    live-host-resource accounting.
    """
    provided: dict[str, str] = {}
    for component in components:
        for key, service in (component.get("provides") or {}).items():
            provided[key] = service
    method_tables = {
        sname: (svc.get("methods") or {})
        for sname, svc in services.items()
    }
    ctx = _Ctx(types, functions, externs)
    lines: list[str] = []
    for test in tests:
        if not test.get("lifecycle"):
            continue
        where = f"lifecycle test {test['name']!r}"
        # issue #1112: the driver's statements are collected here and then
        # emitted one level deeper, inside the per-test async context the
        # `_revl_test_context` wrapper below enters.
        body: list[str] = []
        # issue #2975: every local the driver binds for ITSELF carries the
        # `$revl_` sigil. `$` is not in revl's identifier alphabet (the lexer
        # admits `[A-Za-z_][A-Za-z0-9_]*`), so a user `let` can never spell one.
        # This is the same collision-proof convention the assert temporaries
        # use (`$revl_l`, `$revl_match_N`). Plain `root` was emitted bare and a
        # `let root = call ...` made the generated suite redeclare it, so the
        # whole file failed to parse and the run reported `Tests no tests`
        # instead of naming the binding. tests/test_2975_lifecycle_driver_locals.py
        # derives this set from the emitted source and fails on a bare local.
        #
        # issue #3053: the runtime helpers the driver calls (`plug`,
        # `snapshotRuntime`, `assertNoResidue`, `frameForCtx`) come in under the
        # same sigil from `_runtime_imports`, so they are driver references too
        # and a user binding of one of those spellings cannot shadow them.
        body.append("  const $revl_root = new Context()")
        if any(s.get("step") == "advance" for s in test.get("body") or []):
            # item 102: the clock coeffect is a module-global; reset it so this
            # test's `advance` steps start from t=0 and see only its own timers,
            # independent of any earlier lifecycle test in the file.
            body.append("  host.clockReset()")
        body.append("  const $revl_baseline = $revl_snapshotRuntime($revl_root)")
        body.append("  const $revl_fibers = new Map<string, any>()")
        for step in test.get("body") or []:
            kind = step.get("step")
            if kind == "load":
                component = step["component"]
                cfg = step.get("config") or {}
                cfg_items = ", ".join(
                    f"{_ident(field, 'config field')}: {_expr(value, ctx)}"
                    for field, value in cfg.items())
                body.append("  {")
                # issue #3053: the load block's own fiber handle carries the
                # `$revl_` sigil too. A bare `_f` shadowed a lifecycle `let _f`
                # for the whole block, so a config expression that read the
                # binding (in the initializer's own TDZ) threw a ReferenceError.
                body.append(f"    const $revl_f = $revl_plug($revl_root, {component}, {{{cfg_items}}})")
                body.append("    await $revl_f")
                body.append(f"    $revl_fibers.set({_string(component)}, await $revl_f)")
                body.append("    await _revl_settle()")
                body.append("  }")
            elif kind == "unload":
                component = step["component"]
                body.append(f"  await (await $revl_fibers.get({_string(component)})).dispose()")
                body.append("  $revl_fibers.delete(" + _string(component) + ")")
                body.append("  await _revl_settle()")
            elif kind == "call":
                key = step["key"]
                service = provided.get(key)
                if service is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: no provider for key {key!r}")
                method = (method_tables.get(service) or {}).get(step["method"])
                if method is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: unknown method {step['method']!r}")
                args = ", ".join(_expr(arg, ctx) for arg in step.get("args") or [])
                await_ = "await " if method.get("async") else ""
                call = (f"$revl_root.{_ident(_host_key(key), 'provision key')}."
                        f"{_method_ident(step['method'])}({args})")
                bind = step.get("bind")
                if bind is not None:
                    body.append(f"  const {_ident(bind, 'lifecycle binding')} = {await_}{call}")
                else:
                    body.append(f"  {await_}{call}")
                body.append("  await _revl_settle()")
            elif kind == "assert":
                # reuse the pure-test assert rendering (equality goes through
                # revlEq + vitest's matcher, with both sides in the message)
                _v3_stmt(step, ctx, body, 2, test_mode=True)
            elif kind == "advance":
                # item 102: drive the clock coeffect forward. A firing is a
                # deterministic timeline step, so `_revl_settle` after it lets
                # the fired body's async work (if any) settle before the next
                # statement observes it (docs/time-coeffect.md §advance).
                body.append(f"  host.clockAdvance({int(step['ms'])})")
                body.append("  await _revl_settle()")
            elif kind == "assert_no_residue":
                body.append("  // R4 + R1: same introspection the py reference")
                body.append("  // tier's `assert no_residue` performs.")
                body.append("  $revl_assertNoResidue($revl_root, $revl_baseline)")
            elif kind == "abort":
                # issue #1911 (the py reference tier's item 377): drive the
                # enclosing session's 245 abort. `Frame.abort()` is this tier's
                # session-level reject seam (backends/typescript/runtime.ts):
                # it marks the frame ABORTING before its unload, so `drain`
                # leaves `committed` false and every transactional entry —
                # activation-body and method-deferred alike — replays its
                # inverse instead of committing the mutation. Mark EVERY live
                # frame first, THEN dispose LIFO: a teardown that reaches
                # another still-live component must already see it rejecting
                # (the ordering py's single `begin_abort` call implies).
                body.append("  // mark every live activation aborting, so its teardown")
                body.append("  // reverts rather than commits (item 245).")
                body.append("  for (const _fiber of Array.from($revl_fibers.values())) {")
                body.append("    $revl_frameForCtx(_fiber.ctx)?.abort()")
                body.append("  }")
                body.append("  for (const _fiber of Array.from($revl_fibers.values()).reverse()) {")
                body.append("    try {")
                body.append("      await _fiber.dispose()   // replay the witnessed inverses")
                body.append("    } catch {")
                body.append("      // a fiber whose teardown throws must not stop the")
                body.append("      // LIFO unwind; py's `abort` step swallows the same")
                body.append("    }")
                body.append("  }")
                body.append("  $revl_fibers.clear()")
                # the aborted session is over: py resets its session owner here,
                # so a component loaded after the abort is a clean new session
                # and never inherits the aborted verdict. On this tier the bit
                # lives on the frame (a fresh activation builds a fresh one),
                # so clearing the map is the whole reset.
                body.append("  await _revl_settle()")
            else:  # pragma: no cover — the lowerer's lifecycle steps are all above
                raise EmitError(f"{where}: unknown lifecycle step {kind!r}")
        # One `extend` per region rather than a statement per emitted line: a
        # lifecycle driver is a small number of regions, and the corpus reaches
        # them through a document with in-file tests (issue #1911's
        # `lifecycle_abort.rvl`). The pass-over `continue` above — a lifecycle
        # test seen by the plain-test driver — is the statement the
        # mirrored-emitter ledger still carries, because `_emit_v3` splits the
        # two lists before either driver runs.
        lines.extend([
            f"it({_string(test.get('name'))}, async () => {{",
            "  // drives the composition on a real cordis context and",
            "  // proves no residue after LIFO teardown (FR-5 / §7.1). It runs with",
            "  // the module's entry async context restored, so ambient context an",
            "  // earlier test in this file bound with `AsyncLocalStorage.enterWith`",
            "  // is not in scope here — the py tier's per-`asyncio.run` per-test",
            "  // isolation, on this tier (issue #1112).",
            "  await _revl_test_context(async () => {",
        ])
        lines.extend(("  " + line if line else line) for line in body)
        lines.extend(["  })", "})", ""])
    return lines


def _context_augmentation(components: list) -> list[str]:
    """Typed committed-view access: `ctx.<key>` for every key the file touches.

    Provisions *and* requirements. A component reads a required service as
    `ctx.<key>` exactly as it reads one it provides, and cordis's `Context`
    has no such member until something declares it — so augmenting with
    provisions alone typechecks a component that happens to provide what it
    needs and rejects every real consumer. That is the TypeScript instance of
    the rust `requires` bug (docs/conformance.md); both were invisible to an
    emit-only sweep. Repeating a key across emitted files is safe: identical
    interface members merge.
    """
    keys: dict[str, str] = {}
    for component in components:
        for key, service in (component.get("provides") or {}).items():
            if key in keys and keys[key] != service:
                raise EmitError(f"provision key {key!r} bound to two services (G2)")
            keys[key] = service
    for component in components:
        for key, service in (component.get("requires") or {}).items():
            if key in keys and keys[key] != service:
                raise EmitError(
                    f"service key {key!r} is required as {service!r} but "
                    f"provided as {keys[key]!r}")
            keys[key] = service
    if not keys:
        return []
    return (["declare module 'cordis' {", "  interface Context {"]
            + [f"    {_host_key(key)}: {service}" for key, service in keys.items()]
            + ["  }", "}", ""])


def _uses_spawn(ir: dict) -> bool:
    """True iff any component body contains a `spawn` acquisition node, so the
    module must import the `spawn` runtime helper. Non-spawning documents skip
    the import entirely and stay byte-identical to the pre-feature output."""
    found = False

    def walk(node) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            if node.get("kind") == "spawn":
                found = True
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("components"))
    return found


def _uses_routes(ir: dict) -> bool:
    """True iff any component carries a routed require (item 162's `routes` IR),
    so the module imports `realmLabel` and emits the router helper. A document
    with no routed require stays byte-identical to the pre-feature output."""
    return any(c.get("routes") for c in ir.get("components") or [])


def _uses_lifecycle_tests(ir: dict) -> bool:
    """True iff the document carries any `lifecycle test` block (§7.1), so the
    module imports the runtime's plug + residue-introspection helpers and the
    value `Context` import those drivers need."""
    return any(t.get("lifecycle") for t in (ir.get("tests") or []))


def _uses_lifecycle_abort(ir: dict) -> bool:
    """True iff some `lifecycle test` drives a session `abort` (issue #1911), so
    the module imports the runtime's `frameForCtx` — the handle that step uses to
    reach a live activation's frame and mark it rejecting before its unload
    (`Frame.abort`, the item 318 seam). An abort-free document stays
    byte-identical to before the step existed."""
    return any(step.get("step") == "abort"
               for t in (ir.get("tests") or [])
               for step in (t.get("body") or []))


def _uses_frame(ir: dict, doc_ctx: "_Ctx") -> bool:
    """True iff some component registers a transactional (witnessed) or
    compensation entry (item 243 Slice 2b), reusing `_needs_frame` per
    component — the document-level check the import line needs, ahead of any
    per-component rendering. A document with neither feature imports no
    `record`; `Frame` itself is imported whenever any component brackets at
    all (`_uses_bracket_frame`), because a bracket's Phase-1 guard records
    into it."""
    return any(_needs_frame(c, doc_ctx) for c in ir.get("components") or [])


def _uses_bracket_frame(ir: dict) -> bool:
    """True iff some component yields a bracket disposer, so the module needs
    the `Frame` import for `Frame.bracket`'s Phase-1 guard (`_has_bracket`)."""
    return any(_has_bracket(c) for c in ir.get("components") or [])


def _codec_types(type_name: str, types: dict) -> dict:
    """The record/variant specs `type_name` reaches, by name (issue #3611). The
    frontend refused a cyclic or inexpressible type, so the walk is finite."""
    out: dict = {}

    def walk(name: str) -> None:
        if not name:
            return
        if "[" in name and name.endswith("]"):
            depth, start = 0, name.index("[") + 1
            for i in range(start, len(name) - 1):
                ch = name[i]
                if ch == "[":
                    depth += 1
                elif ch == "]":
                    depth -= 1
                elif ch == "," and depth == 0:
                    walk(name[start:i].strip())
                    start = i + 1
            walk(name[start:-1].strip())
            return
        spec = types.get(name)
        if name in out or not isinstance(spec, dict):
            return
        if spec.get("kind") == "record":
            out[name] = {"kind": "record", "fields": dict(spec.get("fields") or {})}
            for ftype in out[name]["fields"].values():
                walk(ftype)
        elif spec.get("kind") == "variant":
            cases = [{"name": c.get("name"), "payload": c.get("payload")}
                     for c in spec.get("cases") or []]
            out[name] = {"kind": "variant", "cases": cases}
            for case in cases:
                walk(case["payload"] or "")

    walk(type_name)
    return out


def _codec_imports(ir: dict) -> list:
    """The runtime codec names a document's `decode`/`encode` nodes call
    (issue #3611), in a fixed order; empty for a document with neither."""
    found: set = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "decode" and "schema" in node:
                found.add("revlDecode")
            elif node.get("kind") == "encode" and "type" in node:
                found.add("revlEncode")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    for section in ("functions", "tests", "components"):
        walk(ir.get(section))
    return [name for name in ("revlDecode", "revlEncode") if name in found]


def _runtime_imports(ir: dict, runtime_import: str, doc_ctx: "_Ctx") -> str:
    """The `import { ... } from '<runtime>'` line. `spawn` is added only when a
    spawn node is present (docs/design-v2-instances.md phase 2); the lifecycle
    drivers add `plug` + the no-residue introspection (FR-5, §7.1)."""
    names = ["host"]
    if _uses_frame(ir, doc_ctx):
        # item 243 Slice 2b: a document with a transactional (witnessed) or
        # compensation entry imports `Frame`, the activation's teardown
        # accumulator (docs/design/teardown-contract.md), and `record` so a
        # witnessed/compensating extern's own `@ts` body can participate in
        # the same shared observability trace every host builtin uses. A
        # document using neither feature imports neither name — byte-identical
        # to before this slice.
        names += ["Frame", "record"]
    elif _uses_bracket_frame(ir):
        # a bracket-only document imports `Frame` alone: its brackets record a
        # Phase-1 `bracket-fault` into one (see `_bracket_yield`), but nothing
        # here reaches a witnessed/compensating extern's `@ts` body, so
        # `record` stays out.
        names.append("Frame")
    # issue #1369: a computer-use extern's exported wrapper (`uiCrossing`)
    if doc_ctx.ui_externs:
        exts = {e.get("name"): e for e in ir.get("externs") or []}
        if any(not exts.get(n, {}).get("async") for n in doc_ctx.ui_externs):
            names.append("uiCrossing")
        if any(exts.get(n, {}).get("async") for n in doc_ctx.ui_externs):
            names.append("uiCrossingAsync")
    if _uses_routes(ir):
        # item 167: the router resolves its worker realms by label.
        names.append("realmLabel")
    if _uses_spawn(ir):
        names.append("spawn")
    # item 259 slice 3: the fan-out helpers, only when some activation body
    # actually fans a group out, so every other module is byte-identical.
    names += _parallel_imports(ir, doc_ctx, names)
    # issue #3611: `decode`/`encode` call the runtime codec
    names += _codec_imports(ir)
    if "Task[" in json.dumps(ir):
        names.append("type RevlTask")
    if _uses_lifecycle_tests(ir):
        # issue #3053: the lifecycle driver is the only code that calls these
        # runtime helpers, and it calls them on ITS OWN behalf, so each is
        # imported under the `$revl_` sigil the driver's locals already carry
        # (issue #2975). `$` is not in revl's identifier alphabet, so a
        # lifecycle `let plug = call ...` / `let snapshotRuntime = ...` emits a
        # bare user binding beside a driver that never spells that bare name.
        # The plain imports made the user's `const snapshotRuntime` the only
        # `snapshotRuntime` in the driver's scope, so the driver's earlier call
        # hit the temporal dead zone.
        names += ["plug as $revl_plug",
                  "snapshotRuntime as $revl_snapshotRuntime",
                  "assertNoResidue as $revl_assertNoResidue"]
        if _uses_lifecycle_abort(ir):
            # issue #1911: only a test that drives an `abort` step reaches the
            # runtime's session-level reject seam (`frameForCtx` -> `Frame.abort`),
            # so an abort-free document imports exactly what it did before.
            names.append("frameForCtx as $revl_frameForCtx")
    return f"import {{ {', '.join(names)} }} from '{runtime_import}'"


def _emit_v1(ir: dict, *, runtime_import: str) -> str:
    """Emit a v1/v2 component module (docs/backend-ir.md)."""
    if not isinstance(ir, dict):
        raise EmitError("IR document must be an object")
    if ir.get("ir_version") not in (1, 2):
        raise EmitError(f"unsupported ir_version: {ir.get('ir_version')!r}")

    services = ir.get("services") or {}
    components = ir.get("components") or []
    # One document-level context threaded into every component body, so a
    # component that spells a top-level call as a `fn` node resolves it, and a
    # 2.0 expression mixed into the body renders against the same type context.
    doc_ctx = _Ctx(ir.get("types") or {}, ir.get("functions") or [],
                   ir.get("externs") or [], services=services)

    out: list[str] = [
        "// Generated by revl backends/typescript/emit.py — do not edit.",
        "// Target runtime: cordis v4 (https://github.com/cordiverse/cordis).",
        "import type { Context } from 'cordis'",
        _runtime_imports(ir, runtime_import, doc_ctx),
        "",
    ]

    # A v1/v2 component body carries ordinary expressions too (`if (config.limit
    # < 1)`, Int arithmetic in a method body), so it needs the same helpers a
    # 2.0 document does — without this a v1 module referencing `revlI64` or
    # `revlEq` would emit a call to a function that is not there.
    out.extend(_revl_helpers(ir))

    # item 167: the emitted realization of a routed require (item 162's `routes`
    # IR), mirroring src/revl/run.py::_Router. Emitted only for a routed-require
    # program, so a document with no routed require is byte-identical.
    if _uses_routes(ir):
        out.append(_TS_ROUTER_SRC)
        out.append("")

    # Service interfaces (coeffect interfaces, DESIGN.md §3.1).
    for sname, service in services.items():
        _ident(sname, "service")
        out.append(f"export interface {sname} {{")
        for mname, method in (service.get("methods") or {}).items():
            mname = _method_ident(mname)
            # v1/A6: typed signatures derived from the service declaration
            params = ", ".join(
                f"{_ident(p.get('name'), 'parameter')}: {_ts_type(p.get('type'))}"
                for p in method.get("params") or []
            )
            returns = _ts_type(method["returns"]) if method.get("returns") else "void"
            # services 2.0 §5: an async operation returns a Promise on this tier.
            if method.get("async"):
                returns = f"Promise<{returns}>"
            if method.get("emission"):
                out.append("  /** emission — crosses the system boundary (DESIGN.md §3.5) */")
            if method.get("idempotent"):
                out.append("  /** idempotent — safe to re-deliver; the runtime may "
                           "auto-retry a transient failure (item 44) */")
            # quoted for a reserved word: in an interface, a bare `new(..)`
            # is a construct signature, not a method named `new`
            out.append(f"  {_prop_key(mname, 'method')}({params}): {returns}")
        out.append("}")
        out.append("")

    out.extend(_context_augmentation(components))

    seen = set()
    for component in components:
        if component.get("name") in seen:
            raise EmitError(f"duplicate component name: {component.get('name')!r}")
        seen.add(component.get("name"))
        out.extend(_component(component, services, doc_ctx))
        out.append("")

    return "\n".join(out).rstrip() + "\n"


def _emit_v3(ir: dict, *, runtime_import: str,
             tolerate_unreached_externs: bool = False,
             record: bool = False) -> str:
    """Emit an IR v3 module: types, pure functions, externs, tests, and any
    v1-shaped component bodies carried alongside them.

    *tolerate_unreached_externs* is the ts test runner's flag (issue #3454):
    an extern with no `@ts` body that no selected test reaches emits a throwing
    stub instead of refusing the whole module."""
    services = ir.get("services") or {}
    components = ir.get("components") or []
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    if not components and not types and not functions and not externs and not tests:
        raise EmitError("IR document has no components, types, functions, externs, or tests")
    # Document-level context for component bodies (see _emit_v1); pure fn/test
    # bodies build their own below, matching the pre-refactor per-pass split.
    doc_ctx = _Ctx(types, functions, externs, services=services)
    doc_ctx.ui_externs, doc_ctx.ui_scopes = _ui_transaction_facts(ir)
    # item 259 slice 3: the checked fan-out plan, per component (empty when no
    # body has a parallel group, so every such module is byte-identical).
    doc_ctx.parallel_plan = _ts_parallel_step_groups(ir)

    out: list[str] = [
        "// Generated by revl backends/typescript/emit.py — do not edit.",
        "// Target runtime: cordis v4 (https://github.com/cordiverse/cordis).",
        # lifecycle drivers construct a live Context, so they need the value,
        # not just the type; pure documents keep the type-only import.
        ("import { Context } from 'cordis'"
         if _uses_lifecycle_tests(ir) else "import type { Context } from 'cordis'"),
        _runtime_imports(ir, runtime_import, doc_ctx),
    ]
    if tests:
        out.append("import { expect, it } from 'vitest'")
    if _uses_lifecycle_tests(ir):
        # issue #1112: per-test async-context isolation for the lifecycle
        # drivers (see `_emit_ts_lifecycle_tests`). A module-top ESM import of
        # a node builtin, which both vitest and plain node resolve; emitted
        # only when a lifecycle driver is, so every other document stays
        # byte-identical to before.
        out.append("import { AsyncLocalStorage } from 'node:async_hooks'")
    # item 396 option B: a `@ts ref` extern emits a lazy thunk that resolves the
    # ref'd module at CALL time through a root the runner provides (so the
    # artifact text stays machine-independent) and imports the symbol then —
    # never a module-top static import (which would run host code at module
    # evaluation, the load-time execution point B forbids, and could not resolve
    # from the _gen placement anyway). Emitted only when some extern carries a
    # ts ref, so a ref-free module is byte-identical.
    if any(ext.get("refs", {}).get("ts") for ext in externs):
        out.append("import { createRequire as _revl_createRequire } from 'node:module'")
        out.append("import { pathToFileURL as _revl_pathToFileURL } from 'node:url'")
        out.append("import * as _revl_pathmod from 'node:path'")
    out.append("")

    if any(ext.get("refs", {}).get("ts") for ext in externs):
        out.extend(_emit_ts_ref_runtime())

    out.extend(_revl_helpers(ir))
    if record:
        # REVL_WAL record mode (docs/crash-recovery.md): the durable WAL sink
        # the journalled emission wrappers write through, and the terminal
        # marker the runner stamps on a clean unload. Emitted only in record
        # mode, so every other module is byte-identical.
        out.append(_TS_WAL_PREAMBLE)
        out.append("")
    if _uses_lifecycle_tests(ir):
        out.append("const _revl_settle = () => new Promise<void>((resolve) => setTimeout(resolve, 0))")
        # issue #1112: per-test async-context isolation. The py reference tier
        # runs every lifecycle driver under its own `asyncio.run`, so a
        # contextvar a test binds dies with that test; the ts tier ran every
        # driver in one shared async context, so an `@ts` extern that binds
        # ambient context with `AsyncLocalStorage.enterWith` polluted every
        # later test in the file. On node >= 24 the binding is confined by
        # AsyncContextFrame and the escape does not happen at all, which is
        # what makes this expensive: it reads as "fails on ubuntu, passes on
        # macOS" when the real variable is the node version (22 on CI, 26 on a
        # dev machine). Captured ONCE at module evaluation — the file's entry
        # context, the ts analogue of the context each `asyncio.run` copies —
        # and re-entered per test, so what an earlier test bound is not in
        # scope for the next one.
        #
        # `AsyncResource.runInAsyncScope` is NOT enough on its own here, and
        # was measured not to be: a driver awaits its `load` step before any
        # extern runs, so the `enterWith` lands on a promise continuation that
        # has already left the resource's synchronous scope.
        out.append("const _revl_test_context = AsyncLocalStorage.snapshot()")
        out.append("")

    if types:
        out.extend(_emit_ts_types(types))
    if externs:
        out.extend(_emit_ts_externs(
            externs, doc_ctx.ui_externs,
            _reached_extern_names(ir) if tolerate_unreached_externs else None,
            record=record))
    if functions:
        out.extend(_emit_ts_functions(functions, types, externs))
    if tests:
        pure = [t for t in tests if not t.get("lifecycle")]
        lifecycle = [t for t in tests if t.get("lifecycle")]
        if pure:
            out.extend(_emit_ts_tests(pure, types, functions, externs))
        if lifecycle:
            out.extend(_emit_ts_lifecycle_tests(
                lifecycle, types, functions, externs,
                ir.get("services") or {}, components))

    # Service interfaces (coeffect interfaces, DESIGN.md §3.1). This document
    # declares its record/ADT types (emitted above by _emit_ts_types), so a
    # record referenced only here — never in a component body — still renders by
    # name and resolves to its emitted interface.
    known_types = frozenset(types)
    for sname, service in services.items():
        _ident(sname, "service")
        out.append(f"export interface {sname} {{")
        for mname, method in (service.get("methods") or {}).items():
            mname = _method_ident(mname)
            params = ", ".join(
                f"{_ident(p.get('name'), 'parameter')}: {_ts_type(p.get('type'), known_types)}"
                for p in method.get("params") or []
            )
            returns = (_ts_type(method["returns"], known_types)
                       if method.get("returns") else "void")
            # services 2.0 §5: an async operation returns a Promise on this tier.
            if method.get("async"):
                returns = f"Promise<{returns}>"
            if method.get("emission"):
                out.append("  /** emission — crosses the system boundary (DESIGN.md §3.5) */")
            if method.get("idempotent"):
                out.append("  /** idempotent — safe to re-deliver; the runtime may "
                           "auto-retry a transient failure (item 44) */")
            # quoted for a reserved word: in an interface, a bare `new(..)`
            # is a construct signature, not a method named `new`
            out.append(f"  {_prop_key(mname, 'method')}({params}): {returns}")
        out.append("}")
        out.append("")

    out.extend(_context_augmentation(components))

    seen = set()
    for component in components:
        if component.get("name") in seen:
            raise EmitError(f"duplicate component name: {component.get('name')!r}")
        seen.add(component.get("name"))
        out.extend(_component(component, services, doc_ctx))
        out.append("")

    return "\n".join(out).rstrip() + "\n"


# ------------------------------------------------------------ typed holes

def _refuse_holes(ir: dict) -> None:
    """A typed hole is an unmet obligation, not code (docs/holes.md).

    Emitting one would put a placeholder into TypeScript and make tsc the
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
        f"refusing to emit TypeScript: this document still has {len(found)} typed "
        f"hole(s) — {where}. A hole type-checks so the surrounding draft can "
        f"be checked, but it has no implementation and there is nothing to "
        f"lower. Fill every hole, then emit (docs/holes.md)."
    )

# A `fault test` is executed by driving a real activation and inspecting the
# runtime's residue afterwards (docs/fault-tests.md).  The cordis (TS) tier
# has no such driver, so it is refused loudly instead of being dropped on the
# floor: a silently-missing fault test is a guarantee nobody is checking.
def _refuse_fault_tests(ir) -> None:
    fault_tests = (ir or {}).get("fault_tests") or []
    if not fault_tests:
        return
    names = ", ".join(repr(unit.get("name")) for unit in fault_tests)
    raise EmitError(
        f"fault tests do not lower to the cordis (TS) tier ({names}) — `fault test` runs "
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
    `_emit_tests`); the doc-specified ts mechanism (`it.skip` for an
    unconditional skip, a `ctx.skip()` wrapper for `skip when`) is the
    cross-tier port follow-up. Until that lands this tier refuses, naming the
    tier, the test and the reason, so the gate reports TIER_REFUSED and no
    runner can silently execute a skipped body."""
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
        f"`skip` on {named}: the ts tier does not implement the skip modifier "
        f"yet, so it refuses the document rather than run a skipped test's "
        f"body and count it as passed "
        f"(docs/design/dx/1-test-and-assert.md #3449). Run it on the py tier, "
        f"or drop the `skip` modifier for this tier."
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
        refuse_deferred_on_ownerless_tier(ir, "typescript")
        refuse_approval_on_ownerless_tier(ir, "typescript")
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
        refuse_validated_on_unvalidating_tier(ir, "typescript")
    except RevlError as exc:
        raise EmitError(exc.message) from None





def _emit_temporal(ir: dict) -> str:
    """Dispatch to the Temporal emission target (roadmap item 253, §4).

    `--target temporal` is a rendering MODE of this emitter, not a new tier. The
    Temporal sink lives in the sibling `emit_temporal.py` and reuses this
    module's machinery, so this module is registered as `sys.modules["emit"]`
    and its directory put on the path before the import, whatever name the
    caller loaded emit.py under (`revl_typescript_emit`, a per-test name,
    or `__main__`)."""
    import importlib
    import os
    import sys as _sys
    import types

    here = os.path.dirname(os.path.abspath(__file__))
    added_path = here not in _sys.path
    if added_path:
        _sys.path.insert(0, here)
    # Point the canonical name `emit` at THIS module's namespace so the sink's
    # `from emit import ...` shares one `EmitError` class and one renderer set.
    # emit.py is loaded under several names (`revl_typescript_emit` for
    # the bundle, a per-test name, `__main__` for the standalone CLI) and is not
    # always registered in sys.modules under its own `__name__`, so bind a proxy
    # module whose namespace is this one — unless a real `emit` module already
    # carries this exact `EmitError` (the standalone/test load), which we keep.
    existing = _sys.modules.get("emit")
    swapped = existing is None or getattr(existing, "EmitError", None) is not EmitError
    if swapped:
        proxy = types.ModuleType("emit")
        proxy.__dict__.update(globals())
        _sys.modules["emit"] = proxy
    # Both bindings are PROCESS-GLOBAL, and they must not outlive this call.
    # Left in place, the next bare `import emit` anywhere in the process gets
    # this typescript proxy instead of whatever `emit` it asked for: run.py
    # reaches the py backend exactly that way, so a long-lived process that
    # rendered a temporal target and then ran a py composition executed
    # typescript output as python. Restore both on the way out.
    try:
        emit_temporal = importlib.import_module("emit_temporal")
        return emit_temporal.emit_temporal(ir)
    finally:
        if swapped:
            if existing is None:
                _sys.modules.pop("emit", None)
            else:
                _sys.modules["emit"] = existing
        if added_path and here in _sys.path:
            _sys.path.remove(here)


# A module-scope declaration in an emitted helper source.
_TS_MODULE_DECL_RE = re.compile(
    r"^(?:export\s+)?(?:async\s+)?(?:function\*?|const|let|var|class)\s+"
    r"([A-Za-z_$][A-Za-z0-9_$]*)", re.M)

# Issue #3179: every name the helper sources above declare at module scope
# (`revlI64`, `REVL_I64_MIN`, `revlIndex`, ...), read off the sources
# themselves so the local family cannot drift from what the emitter defines.
TS_HELPER_NAMES: frozenset = frozenset(
    decl
    for const, src in list(globals().items())
    if isinstance(src, str) and re.match(r"^_(?:REVL|TS)_\w*(?:HELPER|SRC)$", const)
    for decl in _TS_MODULE_DECL_RE.findall(src)
)


def _case_names(ir: dict) -> frozenset:
    return frozenset(
        c.get("name") for spec in (ir.get("types") or {}).values()
        if isinstance(spec, dict) and spec.get("kind") == "variant"
        for c in spec.get("cases") or []
        if isinstance(c, dict) and isinstance(c.get("name"), str))


def _module_value_names(ir: dict) -> frozenset:
    """The user's module-level value names of *ir* (see `_MODULE_NAMES`)."""
    names = {n.get("name") for key in ("functions", "externs", "components")
             for n in ir.get(key) or [] if isinstance(n, dict)}
    return frozenset(n for n in names if isinstance(n, str)) | _case_names(ir)


def emit(ir: dict, *, runtime_import: str = "../runtime.ts",
         target: str = "cordis",
         tolerate_unreached_externs: bool = False,
         record: bool = False) -> str:
    """Emit one TypeScript module for an IR document (docs/backend-ir.md).

    `target` selects the RENDERING of this emitter (roadmap item 253 §4), a
    dimension orthogonal to `--backend`: `"cordis"` (the default) is this
    backend's native cordis-v4 runtime, byte-identical to before item 253;
    `"temporal"` renders the same IR walk against the Temporal TS SDK. A target
    is NOT a new tier — nothing new to boot or place.

    `tolerate_unreached_externs` is set only by the ts test runner
    (src/revl/test.py, issue #3454): an extern with no `@ts` body that no
    selected test reaches emits a throwing stub instead of refusing the module,
    matching what the py tier does with the same selection. Every other caller
    keeps the strict whole-module refusal."""
    if not isinstance(ir, dict):
        raise EmitError("IR document must be an object")
    if target == "temporal":
        # The Temporal target owns its own closed-allowlist refusal (a derived
        # allowlist, not the cordis tier's open blocklist), so it does not run
        # the cordis refusals below; a hole/fault-test still can't reach it
        # because the frontend never admits one into a mappable component.
        return _emit_temporal(ir)
    if target != "cordis":
        raise EmitError(
            f"unknown emit target {target!r}: this backend renders `cordis` "
            f"(default) or `temporal` (roadmap item 253)")
    _refuse_holes(ir)
    _refuse_deferred_emissions(ir)
    _refuse_validated_emissions(ir)
    _check_host_keys(ir)

    _refuse_fault_tests(ir)
    _refuse_skip_tests(ir)

    version = ir.get("ir_version")
    # The unified `_Ctx` carrying the document type context is built inside
    # each _emit_* pass and threaded into every body (component and 2.0),
    # replacing the former module-global context stack.
    token = _MODULE_NAMES.set(_module_scope(_module_value_names(ir), _case_names(ir)))
    try:
        if version in (1, 2):
            return _emit_v1(ir, runtime_import=runtime_import)
        if version == 3:
            return _emit_v3(ir, runtime_import=runtime_import,
                            tolerate_unreached_externs=tolerate_unreached_externs,
                            record=record)
    finally:
        _MODULE_NAMES.reset(token)
    raise EmitError(f"unsupported ir_version: {version!r}")


def _main(argv: list[str]) -> int:
    args = argv[1:]
    runtime_import = "../runtime.ts"
    # REVL_WAL record mode (docs/crash-recovery.md): `--record` journals every
    # `extern emission fn` to the durable WAL; `revl run` passes it when the
    # caller set REVL_WAL. Without it the module is byte-identical.
    record = False
    if args[:1] == ["--record"]:
        record = True
        args = args[1:]
    if args[:1] == ["--runtime"]:
        if len(args) < 2:
            print("--runtime requires a value", file=sys.stderr)
            return 2
        runtime_import = args[1]
        args = args[2:]
    if len(args) != 1:
        print("usage: python3 emit.py [--runtime <path>] <ir.json|->", file=sys.stderr)
        return 2
    # `-` reads the IR from stdin. Callers used to pass `/dev/stdin`, which
    # works on macOS and fails on a GitHub runner with `OSError: [Errno 6] No
    # such device or address` — the emitted-code tests were red in CI for that
    # reason alone.
    if args[0] == "-":
        ir = json.load(sys.stdin)
    else:
        with open(args[0], "r", encoding="utf-8") as handle:
            ir = json.load(handle)
    # issue #1393: this CLI is how `revl run --backend <tier>` and `revl run
    # --placement` reach the emitter (src/revl/placement.py runs it as a
    # subprocess and relays its stderr verbatim), so an uncaught `EmitError`
    # here is a Python traceback in the operator's terminal, two processes
    # away from the code that raised it. A refusal is an answer: render it the
    # way every other revl refusal renders, `error: <the diagnostic>` on stderr
    # with a nonzero exit. `EmitError` and nothing wider -- an internal emitter
    # fault keeps its traceback, which is what it is.
    try:
        rendered = emit(ir, runtime_import=runtime_import, record=record)
    except EmitError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))

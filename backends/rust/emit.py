"""revl backend-IR -> Rust emitter for the cordis-rs runtime.

Target: `cordis-rs` 0.6.2 (docs.rs/cordis-rs) — a Rust port of cordis 4.x, the
same runtime model the TypeScript backend targets. `emit(ir) -> str` produces
one Rust module (crate root) from an IR document.

Mapping (DESIGN.md §7 — the backend contract is small):

- service     -> `pub trait <Name>: Send + Sync { fn <m>(&self, ...) -> ... }`
- component   -> `pub fn <snake>() -> PluginHandle` built with
                 `plugin_sync` and `Inject`.
- requires    -> `Inject::new([...])` + `ctx.require::<dyn <Svc>>("key")?`
- provides    -> `impl <Svc> for <Comp><Key> { ... }` +
                 `let <key>_box: Box<dyn <Svc>> = Box::new(impl);`
                 `ctx.provide("key", <key>_box)?`  (cordis-rs 0.6.2 stores the
                 box; `require` hands back `Arc<Box<dyn <Svc>>>`, which is why
                 the double indirection is a runtime bound and not emitter
                 waste — item 437 negative result 3)
- effect/undo -> `let x = Arc::new(<acquire>); ctx.effect(label, move || { <undo>; Ok(()) })?;`
- config      -> `#[derive(Clone)] struct <Comp>Config { ... }`, read as `config.<field>`
- emit        -> a plain method call (the emission marker is a revl-checker
                 concern; at runtime it is just a call).
- format      -> `format!(...)`.

Documented limits (tracked in docs/v2.0-roadmap.md):

- Host objects (`Pool`/`Map`/`Job`) are a minimal real runtime: `Map` is a
  thread-safe `HashMap<String, V>` with `V` inferred per site from the IR
  (FR-4 — the session ledger `Map[Str, List[Msg]]` compiles), `Pool` is a real
  bounded connection pool over a deterministic in-memory database, and
  `Job::run` returns a real cancellable future.  Pool/Job semantics are
  defined once for every tier in backends/python/runtime.py under
  ".. _pool-job-semantics:".
- Component `await` steps lower to `plugin_async` + `.await`; cordis-rs drives
  the activation future for the fiber (A1).
- Config `default` values are emitted on `impl Default for <Comp>Config`, and
  the plugin body reconstructs its local config through `..Default::default()`.

CLI: `python3 emit.py <ir.json> [> out.rs]`.
"""

from __future__ import annotations

import json
import math
import re
import sys

__all__ = ["emit", "EmitError"]

CRATE = "cordis-rs"

TYPE_MAP = {
    "Str": "String",
    "Int": "i64",
    "Int32": "i32",
    "Float": "f64",
    "Bool": "bool",
    "Bytes": "Vec<u8>",
    "Unit": "()",
}

_HOST_STUBS = {
    "Pool": {
        "open": ("Self", ["String", "i64"]),
        "close": ("()", []),
        "query": ("Vec<Value>", ["String"]),
        "execute": ("i64", ["String"]),
    },
    "Map": {
        "new": ("Self", []),
        "drop": ("()", []),
        "insert": ("()", ["String", "String"]),
        "remove": ("()", ["String"]),
        "get": ("Option<String>", ["String"]),
    },
    "Job": {
        "run": ("String", ["String"]),
    },
}

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_RUST_RESERVED = {
    "as", "break", "const", "continue", "crate", "else", "enum", "extern",
    "false", "fn", "for", "if", "impl", "in", "let", "loop", "match", "mod",
    "move", "mut", "pub", "ref", "return", "self", "Self", "static", "struct",
    "super", "trait", "true", "type", "unsafe", "use", "where", "while",
    "async", "await", "dyn",
    # Reserved-for-future-use keywords (the Rust Reference, "Keywords"): rustc
    # rejects a binding, fn, type or field named one of these even though no
    # feature uses it yet, so a valid revl identifier that lands on one is a
    # LOUD host-compiler failure the frontend and emitter both accept (#552 B1).
    # `gen` is reserved under edition 2024, which the emitted crate targets.
    "abstract", "become", "box", "do", "final", "macro", "override", "priv",
    "typeof", "unsized", "virtual", "try", "yield", "gen",
}
_EMITTER_RESERVED = {"ctx", "config", "root", "plugin"}

# Rust prelude / cordis names a user *type* must not shadow: the emitter's own
# scaffolding spells them as bare tokens (`Vec<..>`, `String`, `Box<dyn ..>`,
# `Option<..>`, `serde_json::Value`, the `Send` bound), so a user type that
# emitted `struct String { .. }` or `enum Option { .. }` would shadow the
# prelude/import the surrounding module relies on and break the whole crate
# (#552 B2). Reserved only at the type-name position (`role == "type name"`):
# a field, local or param of the same spelling is fine and is left alone.
# `Self` is already a keyword in `_RUST_RESERVED`.
#
# The same position also carries the type declarations the emitter injects at
# module scope (#553 cluster-C, type-name half). The #553 fix covered the
# injected *callables* and `_RUST_TYPE_RESERVED` covered the prelude names, but
# the scaffolding structs the emitter writes itself -- the host-runtime
# `Map`/`Pool`/`PoolState`/`Job`/`JobToken`/`JobHandle`, the stream and
# subscription families, `EventContract`, and the `Revl*` operation structs --
# were never reserved, so a user `type Map = { .. }` emitted a SECOND
# `struct Map`, which rustc rejects as a duplicate definition. Escaping (not
# refusing) is the right posture here: `Map`/`Pool`/`Job` are also live host
# roots (`effect Map.new()`) that the emitter spells as bare tokens, so a
# refusal would make those programs unportable for a spelling reason.
# `_mangle`'s ladder keeps the escape injective (`Map` -> `Map_`,
# `Map_` -> `Map__`).
_RUST_TYPE_RESERVED = frozenset({
    "Vec", "String", "Box", "Option", "Send", "Value",
    # the rest of the prelude and std names the emitted module spells as bare
    # tokens (`Arc<..>`, `Result<..>`, `Ok(..)`, `Some(..)`, a `Sync` bound,
    # `#[derive(Clone, Debug, PartialEq)]`, `impl Default`), issue #1920
    "Result", "Ok", "Err", "Some", "None", "Arc", "Sync", "Sized", "Copy",
    "Clone", "Debug", "PartialEq", "Eq", "Default", "Drop", "Fn", "FnMut",
    "FnOnce", "Iterator", "ToString", "From", "Into",
    # host runtime (emitted as `pub struct Map<V>`, `pub struct Pool`,
    # `struct PoolState`, `pub struct Job`, `pub struct JobToken(..)`,
    # `pub struct JobHandle`)
    "Map", "Pool", "PoolState", "Job", "JobToken", "JobHandle",
    # stream support (`StreamNext`, `StreamState`, `StreamInner`, `Stream`,
    # `StreamRegistry`)
    "StreamNext", "StreamState", "StreamInner", "Stream", "StreamRegistry",
    # subscription support (`SubscriptionState`, `SubscriptionInner`,
    # `Subscription`)
    "SubscriptionState", "SubscriptionInner", "Subscription",
    # event contracts
    "EventContract",
    # `Revl*` operation scaffolding
    "RevlStrOps", "RevlStrListOps", "RevlListOps", "RevlListSearchOps",
    "RevlTimer", "RevlClock", "RevlSpawnHandle", "RevlTeardown",
    "RevlPendingCompensation", "RevlWal",
})

# Issue #3159: the prelude CONSTRUCTORS the emitted body spells as bare tokens
# (`Ok(..)`, `Err(..)`, the `Some`/`None` of an `Opt`). They are reserved at the
# VALUE-name positions a user binding can occupy at module scope, where the
# rename is injective: a module `fn Err` emitted `fn Err(..)` and every
# `Err("denied")` in the module resolved to that fn instead of the constructor,
# so a denial returned `Ok`. `_RUST_TYPE_RESERVED` already carries these names
# for the type-name position (#1920); a fn lives in the value namespace, so it
# needs the same names at its own position. Locals and parameters of these
# spellings are already escaped by the frontend's `_predeclared_mangle` (item
# #320), so only the module-level value positions are added here, and the
# existing ladder keeps `Err` -> `Err_`, `Err_` -> `Err__` distinct.
_RUST_VALUE_RESERVED = frozenset({"Ok", "Err", "Some", "None"})

# The rust helper namespace: the emitted module declares `fn revl_concat`,
# `revl_ftoa`, `REVL_JOURNAL_DEPTH`, ... and a user value of that spelling can
# shadow a bare helper call inside its function (and a module fn collides at
# package scope). Keep the namespace unspellable from user names, the same rule
# the ts, java, go and python emitters apply. An `extern parameter name` is
# excluded because a verbatim `@rust` body spells the parameter by its source
# name.
_REVL_NAMESPACE_RE = re.compile(r"^(?:revl[A-Z_]|REVL_|_revl|_REVL)")

_RUST_VALUE_ROLES = frozenset({
    "arrow parameter", "bind", "binding", "extern name", "function",
    "function name", "loop binding", "match bind", "name", "parameter",
    "parameter name", "setup assign", "setup binding",
})


def _in_revl_namespace(name: str) -> bool:
    """Whether *name* (or a trailing-underscore root of it) is in the emitted
    helper namespace, so a user value of that spelling would shadow a helper."""
    root = name
    while root:
        if _REVL_NAMESPACE_RE.match(root) is not None:
            return True
        if not root.endswith("_"):
            break
        root = root[:-1]
    return False

# Method names that collide with Rust's `Drop::drop` destructor must be renamed.
_METHOD_RENAMES = {"drop": "drop_"}

# Method names that resolve on the SMART POINTER the emitter wraps a service in
# instead of on the user's trait object. A required service is held as
# `Arc<Box<dyn Sv>>` and called `recv.<method>(..)`; under Rust method
# resolution the receiver type `Arc<Box<dyn Sv>>` is tried before auto-deref
# reaches `dyn Sv`, so a method whose name is one `Arc<T>`/`Box<T>` implements
# UNCONDITIONALLY binds to the smart-pointer method and the user body NEVER runs
# — silently for a no-arg unit method (`recv.clone()` becomes `Arc::clone`, its
# result discarded), loudly (a type error) otherwise. `Arc<T>` implements
# `Clone`/`Deref`/`AsRef`/`Borrow` for any `T: ?Sized`, and the inner `Box<T>`
# adds `DerefMut`/`AsMut`/`BorrowMut`; those receiver-method names are the ones
# that shadow. Rename them onto the same injective `_`-ladder as
# `_METHOD_RENAMES` so the trait declaration, every call site, and the bridge
# dispatch agree and the user method is always the one dispatched.
_RUST_SMART_PTR_METHODS = frozenset({
    "clone", "deref", "deref_mut", "as_ref", "as_mut", "borrow", "borrow_mut",
})


def _mname(name: str) -> str:
    """The Rust method name for a revl method, injectively.

    `_METHOD_RENAMES.get(name, name)` sent both `drop` and the equally legal
    revl method name `drop_` to `drop_`, so a component declaring both emitted
    one Rust method twice and the second silently won. Same ladder rule as
    `_mangle`: find the first root reachable by dropping trailing `_` that the
    table renames (or that shadows a smart-pointer method), then re-append the
    `_`s that were dropped, so `drop` -> `drop_` and `drop_` -> `drop__` (and
    `clone` -> `clone_`, `clone_` -> `clone__`) stay distinct. A name with no
    renamed root is returned unchanged. Every rename appends exactly one `_` to
    the ORIGINAL name, so the ladder is injective and no renamed name is itself
    a smart-pointer method or an existing renamed name."""
    root = name
    while root:
        if root in _METHOD_RENAMES:
            return _METHOD_RENAMES[root] + "_" * (len(name) - len(root))
        if root in _RUST_SMART_PTR_METHODS:
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


def _method_ident(name: object) -> str:
    """The ONE Rust spelling of a revl service method, at every site: the trait
    declaration, a provider's impl, a router's impl, the bridge proxy and its
    dispatch, a call through a required service and a lifecycle `call`
    (issue #1512). `_mname` moves a name off the destructor and the smart
    pointer's methods; `_ident` then moves a Rust keyword (`box`, `match`,
    `type`, ...) onto the append-`_` ladder. Every site spelling it through
    here is what keeps them agreeing: the impl named `box_` while the proxy and
    the dispatch said `box`, which rustc refused as a keyword. The contract
    name on the wire and every lookup in the service table stay the revl name."""
    return _ident(_mname(name), "method")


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
# expression renderer (`_render_expr`, wrapped by `_expr`) covering both IR
# dialects, so the table below has a single entry: every kind the frontend can
# produce in either position must render through it, or be deliberately
# refused with a named tier-limit EmitError — never the "unsupported
# expression kind" fall-through. The refused kinds here are genuine tier
# limits, each with a named refusal and a workaround in the emitter.
# tests/test_expr_dispatcher_conformance.py checks this table against
# src/revl/lower.py's EXPR_KINDS and against the renderer's source. `hole` is
# refused at the document level by the pre-emit walk.
EXPR_DISPATCHERS: dict[str, frozenset[str]] = {
    "renderer": frozenset({
        "adt", "arrow", "bin", "builtin", "call", "config", "field", "fn",
        "format", "host", "if", "index", "instance-get", "interp", "len",
        "list", "lit", "maplit", "match", "name", "record", "req", "spawn",
        "un", "var",
    }),
}
EXPR_REFUSED: frozenset[str] = frozenset({
    # functional record update (docs/records.md §6): refused with a named
    # error — "lift it into a helper fn instead"
    "record_update",
    # optional chaining (docs/syntax-2.0.md §3.2): refused with a named
    # error — "unwrap with `match` or `??` for now"
    "optfield", "optcall",
    "hole",
})


def _is_fn_type(name: object) -> bool:
    """Is this surface type a function type, `(P, ...) -> R`?

    A function type is the one surface spelling that is not `Head[Args]`
    (docs/function-types.md), so it can be recognised without a full parse:
    a leading parenthesised group whose closing paren is followed by `->`.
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


# Surface types whose Rust lowering is `Copy` — passing them by value never
# moves, so a repeated by-value use needs no clone. Everything else (Str, List,
# Opt, Map, records, ADTs) lowers to a non-`Copy` owned value.
_RUST_COPY_TYPES = {"Int", "Bool", "Float"}


def _is_list_type(ftype: object) -> bool:
    return isinstance(ftype, str) and ftype.startswith("List[") and ftype.endswith("]")


def _arg_ref_name(arg_node: object) -> str | None:
    """The identifier an argument names, when the argument is a bare variable
    reference (`var`/`name`/`req`) rather than a fresh-temporary expression.

    Only bare references risk a use-after-move: a call, literal, or constructor
    already produces its own owned value, so it is never wrapped.
    """
    if not isinstance(arg_node, dict):
        return None
    kind = arg_node.get("kind")
    if kind == "var":
        return arg_node.get("name")
    if kind == "name":
        return arg_node.get("id") or arg_node.get("name")
    if kind == "req":
        return arg_node.get("name")
    return None


def _body_multi_use(body: object, counts: dict[str, int]) -> None:
    """Count every bare variable reference in a function body, so a binding
    consumed by value more than once can be `.clone()`d at each move.

    A `let`/`for` binding whose surface type the emitter cannot infer (a string
    index, a block expression) is typed None, so `_by_value_arg` cannot tell
    Copy from non-Copy for it. The safe fallback is reuse: a name referenced
    once can always be moved, but a name referenced more than once must clone at
    each by-value use or the second use borrows a moved value (E0382). Only the
    reference kinds (`var`/`name`/`req`) are counted; a binding's def site is a
    plain string field, so it is never miscounted as a use.
    """
    if isinstance(body, dict):
        if body.get("kind") in ("var", "name", "req"):
            ident = body.get("id") or body.get("name")
            if ident is not None:
                counts[ident] = counts.get(ident, 0) + 1
        for value in body.values():
            _body_multi_use(value, counts)
    elif isinstance(body, list):
        for item in body:
            _body_multi_use(item, counts)


def _return_move_names(expr: object) -> frozenset:
    """The names a `return` expression may MOVE rather than clone (issue #2905).

    The function returns once the expression is evaluated, so a name the
    expression reads exactly once is never read again: cloning it into a
    by-value slot only copies a value that is dropped right after. A read
    inside an arrow counts twice, because the closure may run more than once
    and a `move` closure cannot give up what it captured, so a captured name
    still clones. revl values are immutable, so a move cannot be observed, and
    rustc refuses a wrong one at build time (E0382).
    """
    counts: dict[str, int] = {}

    def walk(node: object, in_arrow: bool) -> None:
        if isinstance(node, dict):
            if node.get("kind") in ("var", "name", "req"):
                ident = node.get("id") or node.get("name")
                if ident is not None:
                    counts[ident] = counts.get(ident, 0) + (2 if in_arrow else 1)
            inner = in_arrow or node.get("kind") == "arrow"
            for value in node.values():
                walk(value, inner)
        elif isinstance(node, list):
            for item in node:
                walk(item, in_arrow)

    walk(expr, False)
    return frozenset(n for n, c in counts.items() if c == 1)


def _body_assigned_names(body: object) -> set[str]:
    """Every name a function body ASSIGNS (`x = Some(1)`) after its
    declaration. `_body_multi_use` counts reads only, so a `var` the body
    never reads but later assigns would otherwise look dead to
    `_v3_dead_let_annotation`; the assignment pins its type for rustc, so
    it is not (issue #2497)."""
    names: set[str] = set()
    if isinstance(body, dict):
        if body.get("step") == "assign" and isinstance(body.get("name"), str):
            names.add(body["name"])
        for value in body.values():
            names |= _body_assigned_names(value)
    elif isinstance(body, list):
        for item in body:
            names |= _body_assigned_names(item)
    return names


# Step -> the field(s) carrying the names that step DECLARES. A declaration is
# what makes a name loop-local: the iteration gets its own value, so moving it
# strands nothing. `assign` is deliberately ABSENT — a rebind under a branch
# (`if (c) { s = t }` then `f(s)`) does not re-establish the value on every
# path, so a name merely ASSIGNED in a loop stays repeated.
_DECL_FIELDS = {
    "let": ("name",),
    "for": ("bind",),
    "let-effect": ("bind",),
    "let_pattern": ("names", "rest"),
}


def _decl_site_names(node: dict) -> "list[str]":
    """The binding names a single IR node DECLARES (possibly none).

    A def site is always a plain string field, never a reference node — the
    same fact `_body_multi_use` relies on from the other side. A statement
    spells it in the field `_DECL_FIELDS` names; the two EXPRESSION binders
    carry no `step`, so they are recognised by shape: an `arrow` declares its
    `params`, and a `match` arm (a `pattern` with a payload) declares `bind`."""
    step = node.get("step")
    if step is not None:
        keys = _DECL_FIELDS.get(step) or ()
    elif node.get("kind") == "arrow":
        keys = ("params",)
    elif "pattern" in node:
        keys = ("bind",)
    else:
        keys = ()
    out: list[str] = []
    for key in keys:
        value = node.get(key)
        if isinstance(value, str):
            out.append(value)
        elif value:
            out.extend(name for name in value if isinstance(name, str))
    return out


def _loop_repeated_reads(body: object) -> "set[str]":
    """Names whose reads sit inside a loop body and so execute MORE THAN ONCE,
    even when the body spells the name exactly once (issue #1157).

    `_body_multi_use` is a TEXTUAL reference count with no notion of a loop, so
    a binding the emitter could not type (a ternary initialiser, a block
    expression) that is read once inside a `while`/`for` body counted as
    single-use and was MOVED — sound on the first iteration, E0382 on the
    second. A binding whose surface type IS known never had this problem: the
    known-non-Copy path clones regardless of the count, which is why
    `let caps = emit_caps(pg.fns)` (a call with a declared return type) always
    compiled where `let elem = cond ? xs[0] : ""` did not.

    So a read inside a loop body is a REUSE, and joins the same `ctx.multi_use`
    set the textual count feeds. Two exclusions keep it from cloning what a move
    already handles:

      * a name BOUND inside that loop body is fresh on every iteration, so
        moving it strands nothing (`for (x of xs) { f(x) }` is unchanged); and
      * a `for` iterable is evaluated ONCE, before the loop, so it is read
        outside the frame it opens — `_movable_for_iterables` keeps deciding
        that position on the textual count alone.

    A `while` CONDITION is inside the frame: it is re-evaluated per iteration
    exactly as the body is. The analysis nests, so a binding introduced by the
    outer loop and read only by an inner one is still repeated.
    """
    repeated: set[str] = set()
    # One (reads, bound) frame per enclosing loop body, innermost last.
    frames: list[tuple[set[str], set[str]]] = []

    def close(frame: "tuple[set[str], set[str]]") -> None:
        reads, bound = frame
        repeated.update(reads - bound)

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if node.get("kind") in ("var", "name", "req"):
                ident = node.get("id") or node.get("name")
                if ident is not None:
                    for reads, _ in frames:
                        reads.add(ident)
            for name in _decl_site_names(node):
                for _, bound in frames:
                    bound.add(name)
            step = node.get("step")
            if step in ("while", "for"):
                # The `for` iterable runs once, before the loop opens; a `while`
                # condition runs once per iteration, so it belongs to the frame.
                if step == "for":
                    walk(node.get("iterable"))
                frame: tuple[set[str], set[str]] = (set(), set())
                frames.append(frame)
                if step == "for":
                    bind = node.get("bind")
                    if isinstance(bind, str):
                        frame[1].add(bind)
                for key, value in node.items():
                    if key != "iterable":
                        walk(value)
                frames.pop()
                close(frame)
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(body)
    return repeated


def _movable_for_iterables(body: object, multi_use: "set[str]") -> "set[int]":
    """The `id()` of every `for` node whose bare-name iterable may be MOVED
    (`for x in v`) instead of CLONED (`for x in v.clone()`) — item 437f.

    `for x of v` consumes `v` via `.into_iter()`. The emitter clones `v` whenever
    the name is referenced more than once ANYWHERE in the body (`ctx.multi_use`,
    a whole-body count with no liveness), which over-clones the accumulate-then-
    walk shape the self-host emitters use: `v` is built up BEFORE the loop and
    never read after it, so the clone copies a value — every `String` field
    included — that is immediately dropped. The clone is removable exactly when

      * the iterable is a bare local name `v` (not a field/index/call result),
      * the `for` is not nested inside another loop or a closure (a move inside
        an outer loop strands the second iteration, E0382), and
      * every OTHER reference to `v` in the function executes strictly BEFORE the
        loop — so `v` is read neither in the loop body nor in the loop's
        continuation.

    Pre-order position is a conservative proxy for "executes before": the move
    fires only when the number of `v` references seen strictly before the `for`
    node, plus the one iterable reference, equals `v`'s whole-body reference
    count, so ANY reference at or after the loop (its body included) leaves the
    clone in place. Mutually-exclusive branch siblings can only make the check
    fail, never wrongly pass, so the result stays sound. A single-use iterable is
    already a move (`_by_value_tail`), so only names in `multi_use` are candidates.
    """
    total: dict[str, int] = {}
    _body_multi_use(body, total)
    movable: set[int] = set()
    seen: dict[str, int] = {}

    def walk(node: object, depth: int) -> None:
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind in ("var", "name", "req"):
                # Count the reference in pre-order, so `seen` holds exactly the
                # references program-order-before the node about to be entered.
                ident = node.get("id") or node.get("name")
                if ident is not None:
                    seen[ident] = seen.get(ident, 0) + 1
            if node.get("step") == "for":
                it = node.get("iterable")
                name = (it.get("id") or it.get("name")) if (
                    isinstance(it, dict)
                    and it.get("kind") in ("var", "name", "req")) else None
                if (name is not None and name in multi_use and depth == 0
                        and seen.get(name, 0) + 1 == total.get(name, 0)):
                    movable.add(id(node))
            inner = depth + 1 if (
                node.get("step") in ("while", "for")
                or kind == "arrow") else depth
            for value in node.values():
                walk(value, inner)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth)

    walk(body, 0)
    return movable


def _boxed_field_read(node: object, ctx: "_V3Ctx") -> bool:
    """Whether the `field` read `node` reads a struct field the boxing pass put
    behind a `Box` (issue #919).

    A recursive struct-field edge is declared `Box<T>` (E0072), and Rust does
    NOT auto-deref a `Box` field in value position — `fn chain(n: Node) ->
    Option<Node> { n.next }` with `next: Box<Option<Node>>` is an E0308. So the
    read site has to unbox, which is what makes boxing a struct field costlier
    than boxing an enum payload (a payload is unboxed once, in the match arm).

    The owner is resolved exactly as `_by_value_field_clone` resolves a field's
    type — walk the `base.f1.f2..` chain to its root BINDING and follow the
    declared field types down — so a nested read (`c.ctx_.caps`) agrees with the
    declaration. An unresolvable chain (an index/call root, a loop binding the
    emitter did not type) reports `False`: the conservative answer, since
    `boxed_fields` is empty unless a recursive struct-field edge exists at all."""
    if not ctx.boxed_fields:
        return False
    chain: list[str] = []
    cur: object = node
    while isinstance(cur, dict) and cur.get("kind") == "field":
        chain.append(cur.get("name"))
        cur = cur.get("target")
    if not (isinstance(cur, dict) and cur.get("kind") in ("var", "name", "req")):
        return False
    root = cur.get("id") or cur.get("name")
    owner: object = ctx.var_types.get(root) if root else None
    for field in reversed(chain[1:]):
        owner = (ctx.record_field_types(owner).get(field)
                 if isinstance(owner, str) else None)
    return isinstance(owner, str) and (owner, chain[0]) in ctx.boxed_fields


def _by_value_field_clone(arg_node: object, rendered: str,
                          ctx: "_V3Ctx") -> str | None:
    """`f"{rendered}.clone()"` when the by-value argument is a non-Copy field
    read `base.field` whose `base` is used more than once in the body, else
    `None` (let the caller handle it).

    revl field access is a value READ (a copy), never a move-out of the owning
    struct: `is_bad(c.e)` then `IfN {{ cond: c.e, .. }}` reads `c.e` twice, and
    `return c` still needs the whole `c`. Rust would MOVE the non-Copy field out
    of `c` on the first by-value use, stranding every later use of `c`/`c.e`
    (E0382). So a non-Copy field read is cloned exactly when its base binding is
    reused — the same body-level reuse signal `_by_value_arg` uses for a bare
    name. A single-use base (`relabel`'s `n.at`, `n` read once) stays a move,
    byte-identical to before; a Copy field (`p.y: Int`) never clones; and an
    un-inferable base/field type is left untouched (conservative: no needless
    clone, so a fixture the emitter cannot type stays byte-identical)."""
    if not isinstance(arg_node, dict) or arg_node.get("kind") != "field":
        return None
    # Walk a (possibly nested) field chain `root.f1.f2..` down to its root
    # binding: `ck.ctx_.caps` partially moves `ck`, so the root's reuse is what
    # decides the clone, and the field type is resolved along the chain.
    chain: list[str] = []
    cur = arg_node
    while isinstance(cur, dict) and cur.get("kind") == "field":
        chain.append(cur.get("name"))
        cur = cur.get("target")
    if not (isinstance(cur, dict) and cur.get("kind") in ("var", "name", "req")):
        return None  # a root that is itself an index/call is not a plain reuse
    root = cur.get("id") or cur.get("name")
    if root is None or root not in ctx.multi_use:
        return None
    ty = ctx.var_types.get(root)
    for field in reversed(chain):
        ty = (ctx.record_field_types(ty).get(field)
              if isinstance(ty, str) else None)
    # A known-Copy field (`p.y: Int`) never needs a clone; a known non-Copy
    # field, or one whose type the emitter cannot resolve (a loop/match binding
    # root), is cloned — the root is reused, so moving the field out would strand
    # the later use (E0382). An un-inferable Copy field is the only false clone
    # this admits, and cloning a Copy value is sound, just redundant.
    if isinstance(ty, str) and ty.split("[", 1)[0].strip() in _RUST_COPY_TYPES:
        return None
    return f"{rendered}.clone()"


def _by_value_arg(arg_node: object, rendered: str, ctx: "_V3Ctx") -> str:
    """Wrap a by-value free-function argument so the call cannot consume a value
    the caller still needs (E0382). revl passes values, not moves, so a non-Copy
    value argument is `.clone()`d — always sound, since revl values are immutable
    — and a function-typed argument is passed by reference (`&F: Fn`), because an
    `impl Fn(..)` parameter is not `Clone`. Copy scalars and non-identifier
    argument expressions (fresh temporaries) are passed through untouched.

    When the argument's surface type is unknown (a binding the emitter could not
    infer, such as a string index or a block expression), Copy cannot be ruled
    out, so the clone decision falls back to reuse: a name used more than once in
    the body is cloned at each by-value move, while a single-use name is left
    untouched. That keeps a lone move byte-identical to before and clones only
    the reused shape that would otherwise fail to build.

    Inside a `return` expression, a known non-Copy name the expression reads
    only once moves instead (`ctx.return_moves`, issue #2905).
    """
    field_clone = _by_value_field_clone(arg_node, rendered, ctx)
    if field_clone is not None:
        return field_clone
    name = _arg_ref_name(arg_node)
    if name is None:
        return rendered
    if name in ctx.borrowed_params:
        # This argument is a borrowed `&str` parameter reaching an OWNED slot (a
        # `String` callee param, a record field, a constructor payload). An owned
        # `String` is produced with `.to_string()`, never `.clone()` (which stays
        # a `&str`). The borrow analysis keeps a borrowed param out of owned
        # slots, so this is a safety net that materialises rather than miscompiles.
        return f"{rendered}.to_string()"
    ty = ctx.var_types.get(name)
    if ty is not None:
        if _is_fn_type(ty):
            return f"&{rendered}"
        if str(ty).split("[", 1)[0].strip() in _RUST_COPY_TYPES:
            return rendered
        if name in ctx.return_moves:
            return rendered
        return f"{rendered}.clone()"
    if name in ctx.multi_use:
        return f"{rendered}.clone()"
    return rendered


# The concrete surface types that erase to a distinct Rust value (`String`,
# `i64`, `i32`, `f64`, `bool`) and so must be BOXED when they flow into an
# `Any`/`Value` parameter slot (`fn f(v: Value)`). A `Bytes`, record, ADT,
# `Opt`, or already-erased `Any`/`Value` argument is out of this bounded fix:
# the first three have no single canonical serde_json scalar image, and the last
# is already a `Value`.
_ANY_BOXABLE = frozenset(("Str", "Int", "Int32", "Float", "Bool"))

# The ONE container that also has a canonical image: a `List[Any]` is
# `Vec<Value>`, whose elements already carry the erased `serde_json::Value`, so
# the whole list boxes as the JSON array those elements spell. That wrap is the
# exact inverse of `stdlib/value.rvl`'s `value_list` `@rs` body (which reads a
# `serde_json::Value::Array` back out as a `Vec<Value>`), so a list that makes
# the round trip is unchanged. `List[Str]`, `List[Int]`, … stay OUT: their
# elements are `String`/`i64`, not `Value`, so there is no element-wise recovery
# to invert and a guess would be a silent representation change.
_ANY_BOXABLE_LISTS = frozenset(("List[Any]", "List[Value]"))


def _coerce_any_arg(arg_node: object, rendered: str, param_type: object,
                    ctx: "_V3Ctx") -> str:
    """Box a concrete scalar argument that flows into an `Any`/`Value` parameter.

    `Any` (and the `Value` alias) erase to `cordis::Value`, the type-erased box
    the whole rust tier speaks (`stdlib/value.rvl`, `stdlib/json.rvl`): a boxed
    `serde_json::Value` recovered with `v.downcast::<serde_json::Value>()`. A
    concrete `String`/`i64`/`i32`/`f64`/`bool` argument does NOT implement
    `Into<Value>`, so `f(String::from("x"))` against `fn f(v: Value)` fails to
    compile. Wrap it into the SAME representation the callee will recover:
    `Value::new(serde_json::Value::from(<arg>))`. `serde_json::Value` has a
    `From` for each of these scalars, so one uniform wrap covers every case —
    with ONE exception: a non-finite `f64` maps to `Null` through `From`, so a
    `Float` argument boxes through a checked `Number::from_f64` that refuses
    the non-finite case outright (see the `Float` branch below). A non-finite
    `Float` cannot come from a source literal (the frontend refuses it, item
    312) but is ordinary at runtime — `/` is IEEE true division
    (docs/arithmetic.md) — so the `From` mapping would have silently corrupted
    it, which no other tier does.

    Bounded and precise: it fires ONLY when the callee's declared parameter erases
    to the opaque `Value` AND the argument's surface type is a known concrete
    scalar. An argument already typed `Any`/`Value` (e.g. a `value_field(..)`
    result threaded straight through) infers as `Value` and is left untouched, so
    the common pass-through never double-boxes.
    """
    if not isinstance(param_type, str):
        return rendered
    # A function-typed parameter (`(Str) -> Str`, or one nested in a container)
    # never erases to `Value`, and `_rust_type` REFUSES it in the escaping value
    # position `_coerce_any_arg` would query — so it must never be asked. The
    # concrete-scalar `arg_ty` gate below is also the cheaper check, so run it
    # first: a fn-value argument infers as a non-scalar and is filtered before
    # `_rust_type` is ever reached.
    if _is_fn_type(param_type):
        return rendered
    arg_ty = _v3_infer_type(arg_node, ctx)
    if arg_ty not in _ANY_BOXABLE and arg_ty not in _ANY_BOXABLE_LISTS:
        return rendered
    try:
        erased = _rust_type(param_type, ctx.types)
    except EmitError:
        # A container type carrying a nested function type (`List[(Int) -> Int]`)
        # is refused here too; it is not the opaque `Value`, so leave the
        # argument untouched rather than let the probe abort the emit.
        return rendered
    if erased != "Value":
        return rendered
    if arg_ty == "Float":
        # `serde_json::Value::from(f64)` maps a NON-FINITE float to `Null`
        # silently — a substitution of a different value, and the one case the
        # `From` impls do not carry faithfully. A non-finite `Float` is
        # reachable at RUNTIME even though no non-finite literal is spellable:
        # `/` is IEEE true division, so `1.0/0.0` is `inf` on every tier
        # (docs/arithmetic.md, and the frontend refuses only the literal —
        # item 312). Boxing through `from` would therefore hand the callee
        # `Null` where py/ts keep `inf`/`nan`, a cross-tier divergence in the
        # erased value itself. Refuse at the boxing site: the erased slot has
        # no faithful representation for it.
        return (f"Value::new(match serde_json::Number::from_f64({rendered}) {{"
                f" Some(_n) => serde_json::Value::Number(_n),"
                f' None => panic!("a non-finite Float has no representation '
                f'in a dynamic value") }})')
    if arg_ty in _ANY_BOXABLE_LISTS:
        # A `Vec<Value>` whose elements already hold the erased
        # `serde_json::Value` (`_ANY_BOXABLE_LISTS`): rebuild the JSON array
        # `value_list` would read back. An element that is NOT a
        # `serde_json::Value` cannot appear from the stdlib navigation surface
        # this inverts, and maps to `Null` rather than aborting the emit —
        # the same total shape `value_list` gives a non-list receiver.
        return (f"Value::new(serde_json::Value::Array(({rendered}).iter()"
                f".map(|_e| _e.downcast::<serde_json::Value>()"
                f".map(|_j| (*_j).clone())"
                f".unwrap_or(serde_json::Value::Null))"
                f".collect::<Vec<serde_json::Value>>()))")
    return f"Value::new(serde_json::Value::from({rendered}))"


def _borrow_str_arg(arg_node: object, rendered: str, ctx: "_V3Ctx") -> str:
    """Render an argument bound for a borrowed `&str` callee parameter (item 282).

    The callee only reads the string, so the caller lends a borrow instead of
    cloning it. A bare borrowed `&str` parameter passed straight through is
    already a `&str`, so it goes untouched (no needless re-borrow); every other
    string expression — an owned `String` local, a call result — is borrowed
    with `&`, and `&String`/`&&str` both coerce to the `&str` slot.

    A `Str` LITERAL is the exception: `&String::from("lit")` put the literal on
    the heap purely so the `&` had something to point at, and the bare
    `&'static str` fills the slot exactly (item 437b, 588 of the 633 remaining
    sites in the emitted self-host compiler).
    """
    lit = _v3_borrowed_str_lit(arg_node)
    if lit is not None:
        return lit
    name = _arg_ref_name(arg_node)
    if name is not None and name in ctx.borrowed_params:
        return rendered
    # item 437d: a `List` index read (or a field off one) handed to a borrowed
    # `&str` slot only needs a borrow of the element place — `&xs[i]` — not the
    # clone the index read took purely so the `&` had something to point at.
    # Read-only: item 282 only borrows a param the callee cannot mutate or let
    # escape, so the element place stays live for the call.
    place = _v3_strip_index_clone(arg_node, rendered)
    if place is not None:
        rendered = place
    if isinstance(arg_node, dict) and arg_node.get("kind") in _ATOMIC_KINDS:
        return f"&{rendered}"
    return f"&({rendered})"


def _borrow_list_arg(arg_node: object, rendered: str, ctx: "_V3Ctx") -> str:
    """Lend a read-only list parameter as a slice instead of cloning it."""
    name = _arg_ref_name(arg_node)
    if name is not None and name in ctx.borrowed_list_params:
        return rendered
    # item 437d: same as `_borrow_str_arg` — a `List` index read in a borrowed
    # `&[T]` slot borrows the element place (`&xs[i]`, a `&Vec<T>` coercing to
    # `&[T]`) instead of cloning it.
    place = _v3_strip_index_clone(arg_node, rendered)
    if place is not None:
        rendered = place
    if isinstance(arg_node, dict) and arg_node.get("kind") in _ATOMIC_KINDS:
        return f"&{rendered}"
    return f"&({rendered})"


def _by_value_tail(node: object, rendered: str, ctx: "_V3Ctx") -> str:
    """Clone a bare identifier used as the tail VALUE of an `if`-expression
    branch when the same binding is read again in the body.

    Unlike a call argument (always consumed), a branch tail only strands a later
    use when the binding is reused: `let kind = if .. { "arrow" } else { op }`
    moves `op`, so a following `op.len()` borrows a moved value (E0382). A
    single-use tail stays a move (byte-identical to before, no needless clone),
    and a known-Copy binding never clones. Reuse is the same body-level signal
    `_by_value_arg` uses for an un-inferred value.
    """
    name = _arg_ref_name(node)
    if name is None:
        return rendered
    if name in ctx.borrowed_params:
        # A borrowed `&str` param materialised into an owned position (a branch
        # tail typed `Str`) becomes an owned `String` via `.to_string()`, never
        # `.clone()` (which would keep it a `&str`). The borrow analysis keeps a
        # borrowed param out of owned positions, so this is a safety net.
        return f"{rendered}.to_string()"
    ty = ctx.var_types.get(name)
    if ty is not None and str(ty).split("[", 1)[0].strip() in _RUST_COPY_TYPES:
        return rendered
    if name in ctx.multi_use:
        return f"{rendered}.clone()"
    return rendered


def _by_value_reuse(node: object, rendered: str, ctx: "_V3Ctx") -> str:
    """Clone a value used by-value in a position that moves ONLY on reuse -- a
    `match` scrutinee, a list element, a builtin/host method argument, a `for`
    iterable. Unlike `_by_value_arg` (a free-fn/service argument, always passed
    by value, so a known non-Copy is cloned even when used once), these positions
    consume the value in place, so a single use can stay a move (byte-identical
    to before) and only a REUSED binding must clone: a bare non-Copy name read
    again in the body, or a non-Copy field whose base is reused. `_body_multi_use`
    is the reuse signal; a Copy value and a fresh temporary go through untouched."""
    field_clone = _by_value_field_clone(node, rendered, ctx)
    if field_clone is not None:
        return field_clone
    return _by_value_tail(node, rendered, ctx)


# `Str` values that a callee only READS lower to a borrowed `&str` parameter
# instead of an owned `String`, so the call passes a borrow rather than cloning
# the whole string (item 282). These are the string builtins whose *argument*
# reads its operand — after the `RevlStrOps`/`RevlStrListOps` traits take `&str`
# arguments, a `&str` operand coerces into them exactly as a `String` does — so
# a borrowed param handed to one of these arg slots stays read-only.
_STR_READONLY_ARG_BUILTINS = frozenset({
    "concat", "indexOf", "split", "join", "startsWith", "endsWith",
})

# Builtins whose `_v3_builtin` lowering takes its argument BY REFERENCE (`&arg`),
# so the argument is never moved and needs no reuse clone: the read-only string
# ops above plus the Map key probes (`lookup`/`has`/`remove` all borrow `&key`).
# Every other builtin (`push`, `set`, ...) MOVES its non-Copy argument in.
_BORROW_ARG_BUILTINS = _STR_READONLY_ARG_BUILTINS | frozenset({
    "lookup", "has", "remove",
})


# ---------------------------------------------------------------------------
# item 277: the interprocedural `&[char]` view for positional string scanning.
#
# `charAt(i)`/`charCodeAt(i)`/`codepoint_at(i)` lower to `str::chars().nth(i)`,
# which re-walks the string from the front on every access — a Rust `String`
# has no O(1) code-point index — so a positional scan over an n-char string is
# O(n^2). The scoped fix (materialise a `Vec<char>` shadow per FUNCTION) was
# measured and REGRESSES: a scanner threads its buffer down a call chain, so a
# per-function shadow becomes a per-CALL `chars().collect()`, i.e. O(calls*n) of
# allocation replacing O(calls*i) of iteration. The collect has to be hoisted to
# the buffer's OWNER and the view threaded down, which is what this pass does.
#
# A non-`pub` free fn whose `Str` parameter is positionally indexed — or which
# passes that parameter to another fn's viewed slot — grows a synthetic
# companion parameter `<name>_revl_cs: &[char]`, and every call site in the
# document supplies it. Demand propagates UP the call graph to a `pub` entry,
# whose signature is the module's external contract and therefore never changes:
# it materialises `let <name>_revl_cs: Vec<char> = <name>.chars().collect();`
# once at the top of its body and lends `&<name>_revl_cs` down. The collect is
# then paid once per entry call instead of once per access.
#
# The pass only keeps a view it can thread for free. A call site that would have
# to materialise a fresh `Vec<char>` (the argument is not a parameter this
# function already holds a view for) BANS that callee slot, and the fixpoint is
# recomputed without it, so no in-module call site ever gains a collect. That
# retraction is the whole difference from the scoped shape that regressed.
_STR_INDEX_BUILTINS = frozenset({"charAt", "charCodeAt", "codepoint_at"})
# item 333: the builtins a `&[char]` view serves in O(1)/O(len) once it is in
# scope, so a bare-parameter use of any of them SEEDS the view. `slice(a, b)`
# belongs here even though it is not an element index: on a `str` it lowers to
# `chars().skip(a)`, an O(a) front walk, so a scanner that slices its buffer at
# rising offsets (the lexer's `op_at`/`is_triple_at`) is O(n^2) exactly as a
# `charAt` scan is. `length` is deliberately NOT a seed — a lone `.length()`
# bound is one O(n) walk, not a per-position cost, and seeding on it would grow
# a view parameter on nearly every string helper; it still routes through a view
# wherever one already exists for another reason.
_STR_VIEW_SEED_BUILTINS = _STR_INDEX_BUILTINS | frozenset({"slice"})
_CHAR_VIEW_SUFFIX = "_revl_cs"


def _var_ident(node: object) -> "str | None":
    """The identifier a bare variable reference names, else None."""
    if isinstance(node, dict) and node.get("kind") in ("var", "name", "req"):
        return node.get("id") or node.get("name")
    return None


def _str_params_indexed(body: object, params: "set[str]") -> "set[str]":
    """The subset of `params` positionally scanned (`charAt`/`charCodeAt`/
    `codepoint_at`/`slice`) through a BARE reference — the accesses a `&[char]`
    view can serve in O(1)/O(len). A scan on a computed receiver keeps the
    `chars().nth`/`chars().skip` front walk."""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, dict):
            if (node.get("kind") == "builtin"
                    and node.get("method") in _STR_VIEW_SEED_BUILTINS):
                ident = _var_ident(node.get("target"))
                if ident in params:
                    found.add(ident)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(body)
    return found


def _free_fn_calls(body: object,
                   function_names: "frozenset[str] | set") -> list:
    """Every `(callee_name, arg_nodes, repeated)` call to a first-party free
    function in `body`, nested calls included. `repeated` is True when the call
    sits inside a `while`/`for` body or a closure body — the positions where a
    per-call `chars().collect()` would be paid more than once per entry."""
    calls: list = []

    def walk(node: object, repeated: bool) -> None:
        if isinstance(node, dict):
            cname, arg_nodes = _free_fn_call(node, function_names)
            if cname is not None:
                calls.append((cname, arg_nodes, repeated))
            loops = (node.get("step") in ("while", "for")
                     or node.get("kind") == "arrow")
            for key, value in node.items():
                walk(value, repeated or (loops and key == "body"))
        elif isinstance(node, list):
            for value in node:
                walk(value, repeated)

    walk(body, False)
    return calls


def _fn_value_refs(functions: list,
                   function_names: "frozenset[str] | set") -> "set[str]":
    """Function names referenced as a VALUE (not in callee position). Growing a
    synthetic parameter would change such a function's type, so those are
    excluded from the view entirely. Local bindings shadow only subsequent reads
    in their lexical scope, never preceding reads or reads in sibling branches."""
    used: set[str] = set()

    def walk(node: object, bound: "set[str]") -> None:
        if isinstance(node, dict):
            callee = node.get("callee")
            if (node.get("kind") == "call" and isinstance(callee, dict)
                    and _var_ident(callee) in function_names):
                for key, value in node.items():
                    if key != "callee":
                        walk(value, bound)
                return
            ident = _var_ident(node)
            if ident is not None:
                if ident in function_names and ident not in bound:
                    used.add(ident)
                return
            body_bound = bound
            if node.get("step") == "for":
                body_bound = bound | {node.get("bind")}
            elif node.get("kind") == "arrow":
                body_bound = bound | set(node.get("params") or [])
            for key, value in node.items():
                walk(value, body_bound if key == "body" else bound)
        elif isinstance(node, list):
            local_bound = set(bound)
            for value in node:
                walk(value, local_bound)
                if (isinstance(value, dict)
                        and value.get("step") in ("let", "let_pattern")):
                    local_bound.add(value.get("name"))
                    local_bound.update(value.get("names") or [])
                    local_bound.add(value.get("rest"))

    for fn in functions:
        walk(fn.get("body") or [],
             {p.get("name") for p in fn.get("params") or []})
    return used


def _compute_char_views(functions: list) -> tuple:
    """`(view, local)`: the parameter INDICES that carry a `&[char]` view (item
    277), split by mechanism. `view` maps a non-`pub` function to the indices
    that grow a synthetic `<name>_revl_cs: &[char]` parameter (every call site
    appends it); `local` maps a `pub` function — whose signature is the module's
    external contract and never changes — to the indices it materialises as a
    `Vec<char>` local at the top of its body.

    Least fixpoint, then retraction:

      * seed — a `Str` parameter this function positionally indexes directly;
      * grow — a `Str` parameter passed by a BARE reference into another
        NON-`pub` function's viewed slot (the scan helpers thread one buffer, so
        the demand walks up to whoever owns it; a `pub` callee collects its own
        view and so demands nothing of its callers);
      * retract — a viewed slot whose argument at some in-module call site is
        NOT such a bare parameter would need a fresh `chars().collect()` there,
        which is exactly the per-call collect that regressed; that slot is
        banned and the fixpoint recomputed. A `pub` callee cannot grow the
        companion at all, so it collects internally; once per entry call that
        is amortised against the scan the entry performs over the same buffer,
        and it is banned where the call sits inside a loop or closure body.

    Gated like item 282's borrow pass on the module using the stdlib, so a
    stdlib-free module (the self-hosted `emit_rust.rvl` port) emits
    byte-identically. Disabled outright if any identifier already carries the
    `_revl_cs` suffix, so the synthetic name can never capture a user name.
    """
    if not functions or not _functions_use_stdlib(functions):
        return {}, {}
    if _CHAR_VIEW_SUFFIX in repr(functions):
        return {}, {}
    by_name = {fn.get("name"): fn for fn in functions if fn.get("name")}
    function_names = frozenset(by_name)
    params_of = {
        name: [p.get("name") for p in (fn.get("params") or [])]
        for name, fn in by_name.items()
    }
    types_of = {
        name: [p.get("type") for p in (fn.get("params") or [])]
        for name, fn in by_name.items()
    }
    direct: dict = {}
    calls: dict = {}
    for name, fn in by_name.items():
        str_params = {
            p.get("name") for p in (fn.get("params") or [])
            if p.get("type") == "Str"
        }
        indexed = _str_params_indexed(fn.get("body") or [], str_params)
        direct[name] = {
            idx for idx, pname in enumerate(params_of[name])
            if pname in indexed
        }
        calls[name] = _free_fn_calls(fn.get("body") or [], function_names)
    value_refs = _fn_value_refs(functions, function_names)
    banned: set = set()
    for name in value_refs:
        banned |= {(name, i) for i in range(len(params_of[name]))}

    def threaded_index(caller: str, arg_node: object) -> "int | None":
        ident = _var_ident(arg_node)
        if ident is not None and ident in params_of[caller]:
            return params_of[caller].index(ident)
        return None

    while True:
        demand: dict = {name: set() for name in by_name}
        changed = True
        while changed:
            changed = False
            for name in by_name:
                want = set(direct[name])
                for callee, arg_nodes, _rep in calls[name]:
                    if by_name[callee].get("public"):
                        # A `pub` callee keeps its signature and collects its
                        # own view, so it demands nothing of its caller. Without
                        # this the caller would collect a view nobody reads.
                        continue
                    for idx in demand.get(callee, ()):
                        if idx < len(arg_nodes):
                            up = threaded_index(name, arg_nodes[idx])
                            if up is not None:
                                want.add(up)
                want = {
                    idx for idx in want
                    if (name, idx) not in banned
                    and types_of[name][idx] == "Str"
                }
                if want - demand[name]:
                    demand[name] |= want
                    changed = True
        bad: set = set()
        for name in by_name:
            for callee, arg_nodes, repeated in calls[name]:
                if by_name[callee].get("public"):
                    # A `pub` entry keeps its signature and collects internally.
                    # Once per entry call that is amortised against the scan the
                    # entry is about to do over the same buffer; inside a loop or
                    # a closure body it would not be, so that bans the slot.
                    if repeated:
                        bad |= {(callee, idx)
                                for idx in demand.get(callee, ())}
                    continue
                for idx in demand.get(callee, ()):
                    up = (threaded_index(name, arg_nodes[idx])
                          if idx < len(arg_nodes) else None)
                    if up is None or up not in demand[name]:
                        bad.add((callee, idx))
        bad -= banned
        if not bad:
            break
        banned |= bad
    view = {
        name: tuple(sorted(idxs)) for name, idxs in demand.items()
        if idxs and not by_name[name].get("public")
    }
    local = {
        name: tuple(sorted(idxs)) for name, idxs in demand.items()
        if idxs and by_name[name].get("public")
    }
    return view, local


def _char_view_args(callee_name: "str | None", arg_nodes: list,
                    arg_exprs: list, ctx: "_V3Ctx") -> list:
    """The synthetic `&[char]` arguments a call to `callee_name` appends (item
    277). A viewed slot fed by a parameter this scope already holds a view for
    lends that view (free); anywhere else — a test body, a component body, a
    computed argument — the view is materialised at the call, which is always
    correct and is why those call sites were banned from the hot path."""
    view = ctx.fn_char_view.get(callee_name) if callee_name else None
    if not view:
        return []
    out: list = []
    for idx in view:
        if idx >= len(arg_nodes):
            raise EmitError(
                f"char-view arg {idx} missing at call to {callee_name!r}")
        ident = _var_ident(arg_nodes[idx])
        if ident is not None and ident in ctx.char_view_vars:
            out.append(ctx.char_view_vars[ident][1])
        else:
            out.append(f"&({arg_exprs[idx]})"
                       ".chars().collect::<std::vec::Vec<char>>()")
    return out


def _free_fn_call(node: object, function_names: "frozenset[str] | set") -> tuple:
    """`(callee_name, arg_nodes)` when `node` is a call to a first-party free
    function, else `(None, None)`.

    Only free functions declared in this document are borrow-aware: their
    parameter list is under the emitter's control, so a read-only `Str` param
    can be lowered to `&str`. Externs (their `@rs` body is hand-written against
    `String`), constructors, service methods, and closure-valued locals are not,
    so a call to any of those is treated as a by-value boundary.
    """
    if not isinstance(node, dict):
        return None, None
    kind = node.get("kind")
    if kind == "fn":
        name = node.get("name")
    elif kind == "call" and isinstance(node.get("callee"), dict):
        callee = node["callee"]
        name = callee.get("name") if callee.get("kind") == "var" else None
    else:
        return None, None
    if name in function_names:
        return name, node.get("args") or []
    return None, None


def _str_param_escapes(body: object, params: "set[str]",
                       fn_borrow: "dict[str, frozenset]",
                       function_names: "frozenset[str] | set") -> "set[str]":
    """The subset of `params` (a function's `Str` parameter names) that a `&str`
    lowering could NOT represent: they reach a position that needs an owned
    `String`.

    A bare parameter reference is read-only — safe to borrow — only where its
    immediate slot proves it: the receiver of a builtin (every `Str` builtin is
    pure), a `&str` builtin argument, an equality/`+` operand or an interpolation
    hole (all read by reference), or an argument to a free-fn slot the fixpoint
    still holds borrowable. Every other slot (a `return` value, a record field, a
    constructor/ADT payload, a `List` element, a `let` right-hand side, an owned
    call argument) moves the value, so a parameter reached there escapes and must
    stay an owned `String`. Unhandled shapes recurse in the escaping position, so
    the pass only ever borrows a provably read-only parameter.
    """
    escaped: set[str] = set()

    def walk(node: object, safe: bool) -> None:
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind in ("var", "name", "req"):
                ident = node.get("id") or node.get("name")
                if ident in params and not safe:
                    escaped.add(ident)
                return
            if kind == "arrow":
                # A returned closure must own captured strings even if it only
                # reads them; a read-only receiver does not prove a lifetime.
                escaped.update(
                    name for name in params
                    if _v3_mentions_name(node.get("body"), name))
                return
            if kind == "builtin":
                walk(node.get("target"), True)
                arg_safe = node.get("method") in _STR_READONLY_ARG_BUILTINS
                for a in node.get("args") or []:
                    walk(a, arg_safe)
                return
            if kind == "len":
                walk(node.get("target"), True)
                return
            if kind == "interp":
                for _pk, pv in node.get("parts") or []:
                    walk(pv, True)
                return
            if kind == "bin":
                op = node.get("op")
                operand_safe = op in ("==", "!=", "+")
                walk(node.get("left"), operand_safe)
                walk(node.get("right"), operand_safe)
                return
            cname, arg_nodes = _free_fn_call(node, function_names)
            if cname is not None:
                borrow = fn_borrow.get(cname, frozenset())
                for idx, a in enumerate(arg_nodes):
                    walk(a, idx in borrow)
                return
            for value in node.values():
                walk(value, False)
        elif isinstance(node, list):
            for item in node:
                walk(item, safe)

    walk(body, False)
    return escaped


def _functions_use_stdlib(functions: list) -> bool:
    """True when some function body carries a `builtin`/`len` node — the same
    stdlib signal `_uses_stdlib` gates the helper traits on, scoped to functions
    (the only surface the borrow pass reshapes)."""
    found = False

    def walk(node: object) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            if node.get("kind") in ("builtin", "len"):
                found = True
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(functions)
    return found


def _compute_str_param_borrows(functions: list) -> "dict[str, frozenset]":
    """Map each free function to the set of parameter INDICES whose `Str`
    argument the callee only reads, so the call can pass `&str` (a borrow)
    instead of cloning the whole string (item 282).

    This is an interprocedural fixpoint: a parameter threaded straight through to
    another function's parameter is borrowable only when THAT parameter is, and
    the self-host lexer threads `source` through a dozen scan helpers. Start with
    every `Str` parameter a candidate, then repeatedly drop any that
    `_str_param_escapes` finds in an owned position (including a pass-through to a
    slot that has itself just been dropped). The set only shrinks, so it settles.

    A `pub` function is exempt: its signature is the module's external contract,
    called by hand-written Rust (the bench/test harness main, an embedder) that
    expects the owned `Str` lowering (`String`), so its params stay owned. The
    hot per-token clone item 282 targets lives in the module-internal scan
    helpers, which a `pub` entry still lends its owned string to by borrow.

    The pass is gated on the module actually using the stdlib (a `builtin`/`len`
    node in some function): a stdlib-free module retains its existing signatures.
    The self-hosted emitter mirrors this gate and the owned callback/capture
    boundaries.
    """
    if not _functions_use_stdlib(functions):
        return {fn.get("name"): frozenset() for fn in functions}
    function_names = frozenset(
        fn.get("name") for fn in functions if fn.get("name")
    )
    # A function name used as a value has an owned callback ABI.  Rust cannot
    # coerce `fn(&str)` to the declared `fn(String)`/closure slot, so keep every
    # string parameter owned for such functions rather than emitting an invalid
    # indirect call.
    value_refs = _fn_value_refs(functions, function_names)
    borrow: dict[str, frozenset] = {}
    for fn in functions:
        name = fn.get("name")
        if fn.get("public"):
            borrow[name] = frozenset()
            continue
        if name in value_refs:
            borrow[name] = frozenset()
            continue
        borrow[name] = frozenset(
            idx for idx, p in enumerate(fn.get("params") or [])
            if p.get("type") == "Str"
        )
    changed = True
    while changed:
        changed = False
        for fn in functions:
            name = fn.get("name")
            candidates = {
                p.get("name") for idx, p in enumerate(fn.get("params") or [])
                if idx in borrow[name]
            }
            if not candidates:
                continue
            escaped = _str_param_escapes(
                fn.get("body") or [], candidates, borrow, function_names)
            if escaped:
                kept = frozenset(
                    idx for idx in borrow[name]
                    if (fn.get("params") or [])[idx].get("name") not in escaped
                )
                if kept != borrow[name]:
                    borrow[name] = kept
                    changed = True
    return borrow


def _compute_list_param_borrows(functions: list) -> "dict[str, frozenset]":
    """Find internal List parameters used only by read-only operations.

    The fixpoint drops only the parameters that escape (issue #2906): one
    `return acc` no longer makes a read-only `ts` in the same function owned,
    so its callers lend the list instead of copying it.
    """
    names = frozenset(fn.get("name") for fn in functions if fn.get("name"))
    borrow = {
        fn.get("name"): frozenset(
            i for i, p in enumerate(fn.get("params") or [])
            if not fn.get("public") and _is_list_type(p.get("type")))
        for fn in functions
    }

    def escapes(node, candidates, safe, out):
        """Add to `out` every candidate that reaches a consuming position."""
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind in ("var", "name", "req"):
                ident = node.get("id") or node.get("name")
                if ident in candidates and not safe:
                    out.add(ident)
                return
            if kind in ("len", "index"):
                escapes(node.get("target"), candidates, True, out)
                return
            if kind == "builtin":
                read = node.get("method") in ("length", "at")
                escapes(node.get("target"), candidates, True, out)
                for a in node.get("args") or []:
                    escapes(a, candidates, read, out)
                return
            cname, args = _free_fn_call(node, names)
            if cname is not None:
                allowed = borrow.get(cname, frozenset())
                for i, a in enumerate(args):
                    escapes(a, candidates, i in allowed, out)
                return
            for v in node.values():
                escapes(v, candidates, False, out)
        elif isinstance(node, list):
            for v in node:
                escapes(v, candidates, safe, out)

    changed = True
    while changed:
        changed = False
        for fn in functions:
            current = borrow.get(fn.get("name"), frozenset())
            params = fn.get("params") or []
            candidates = {params[i].get("name") for i in current}
            escaped: set = set()
            escapes(fn.get("body") or [], candidates, False, escaped)
            if escaped:
                kept = frozenset(i for i in current if params[i].get("name") not in escaped)
                if kept != current:
                    borrow[fn.get("name")] = kept
                    changed = True
    return borrow


def _render_param_type(borrowed: bool, ftype: object, types: dict) -> str:
    """The Rust type of a free-function parameter, `&str` when the borrow
    analysis lowered this read-only `Str` param to a borrow (item 282), else the
    owned lowering `_rust_type` gives it."""
    if borrowed:
        if _is_list_type(ftype):
            return f"&[{_rust_type(ftype[len('List['):-1].strip(), types, position='param')}]"
        return "&str"
    return _rust_type(ftype, types, position="param")


# A declared function type still has no single Rust lowering — but the choice
# is not a guess once the *position* is known (docs/function-types.md §4).
# `_rust_type` threads that position: a `fn`/`extern` parameter or return is an
# `impl Fn(..)` (rustc monomorphises it, exactly as a hand-written Rust
# signature would), while an *escaping* position — a struct field, an ADT
# payload, a `List`/`Opt`/`Map` element, a service-method signature (a trait
# object's methods must stay object-safe) — still has no representation the
# emitter can construct without boxing arrows at their creation site, so those
# remain refused by name. Locals were never affected: rustc infers their
# closure type.
_FN_TYPE_REFUSAL = (
    "a declared function type ({name}) is not lowerable in an escaping "
    "position on the Rust tier. A `fn`/`extern` parameter or return now lowers "
    "to `impl Fn(..)`, but a value that escapes — a struct field, an ADT "
    "payload, a `List`/`Opt`/`Map` element, or a service-method signature — "
    "wants `Box<dyn Fn(..)>` constructed where the arrow is created, which "
    "revl's type does not yet carry enough position to do. Arrows bound to a "
    "local `let` and called in the same function still lower (rustc infers the "
    "closure type). See docs/function-types.md."
)

# Positions in which `impl Fn(..)` is a valid, monomorphisable lowering: the
# argument and return positions of a free `fn`/`extern`. Everywhere else a
# function type either escapes (must box) or would break trait object-safety.
_IMPL_FN_POSITIONS = frozenset({"param", "return"})


def _rust_fn_type(name: str, types: dict | None, position: str) -> str:
    """A declared function type `(P, ...) -> R` -> its Rust lowering.

    `param`/`return` positions get `impl Fn(P, ...) -> R`; any other position
    escapes and is refused by name (see `_FN_TYPE_REFUSAL`).
    """
    if position not in _IMPL_FN_POSITIONS:
        raise EmitError(_FN_TYPE_REFUSAL.format(name=name))
    params, ret = _split_fn_type(name)
    rendered = ", ".join(_rust_type(p, types) for p in params)
    return f"impl Fn({rendered}) -> {_rust_type(_erase_async(ret), types)}"


def _erase_async(ret: str) -> str:
    """Erase the async color from a function-type return (roadmap item 92/94).

    `Async[T]` colors a first-class callback on the py/ts tiers (async/await);
    the rust tier has no async-fn machinery, so an `Async[T]` return erases to
    its concrete `T` — `(Str) -> Async[Str]` lowers `impl Fn(String) -> String`,
    not the `impl Fn(String) -> Value` that leaked when the unknown `Async` head
    fell through to the opaque `Value` fallback. `Async` is position-restricted
    to a fn-type return (typecheck.py), so this is the only site it reaches here.
    """
    r = ret.strip()
    if r.startswith("Async[") and r.endswith("]"):
        return r[len("Async["):-1].strip()
    return ret


def _split_fn_type(name: str) -> tuple[list[str], str]:
    """Split `(P1, P2, ...) -> R` into its parameter types and return type.

    The leading parenthesised group holds the (comma-separated) parameters; the
    type after the matching `->` is the return, itself a full type. `() -> R`
    yields no parameters.
    """
    text = name.strip()
    depth = 0
    for i, ch in enumerate(text):
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
            if depth == 0:
                inner = text[1:i].strip()
                rest = text[i + 1:].lstrip()
                ret = rest[2:].strip() if rest.startswith("->") else ""
                params = _split_generic(inner) if inner else []
                return params, ret
    raise EmitError(f"malformed function type: {name!r}")


_RUST_TYPE_WORD = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\b")


def _rust_phantom_params(spec: dict) -> list:
    """The type parameters of a generic variant that no case payload names."""
    used = set()
    for case in spec.get("cases") or []:
        used.update(_RUST_TYPE_WORD.findall(str(case.get("payload") or "")))
    return [p for p in spec.get("params") or [] if p not in used]


# issue #2495: the type parameters of the generic function being rendered.
# `_rust_type` answers each as itself (`T`) instead of the erased `Value`;
# `_emit_v3_functions` sets it per function and clears it after.
_V3_FN_TPARAMS: frozenset = frozenset()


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
                for w in _RUST_TYPE_WORD.findall(s)}
        return [t for t in explicit if isinstance(t, str) and t in used]
    for surface in surfaces:
        if not isinstance(surface, str):
            continue
        for word in _RUST_TYPE_WORD.findall(surface):
            if (len(word) == 1 and word.isupper() and word not in declared
                    and word not in found):
                found.append(word)
    return found


def _rust_type(name: object, types: dict | None = None,
               position: str = "value") -> str:
    """Surface type -> Rust type. Unknown named types map to cordis `Value`.

    When `types` is supplied (IR v3), user record/variant names are mapped to
    their emitted Rust type names instead of the opaque `Value` fallback.

    `position` selects the lowering for a declared function type (see
    `_rust_fn_type`); it defaults to the escaping `"value"` position, so a
    function type nested inside a container (`List[(Int) -> Int]`) is refused
    even when the enclosing declaration is a parameter.
    """
    if not isinstance(name, str) or not name:
        return "Value"
    if _is_fn_type(name):
        return _rust_fn_type(name, types, position)
    if name in TYPE_MAP:
        return TYPE_MAP[name]
    types = types or {}
    if name in types:
        return _ident(name, "type name")
    if name in _V3_FN_TPARAMS:
        return name  # issue #2495: a type parameter of the function in hand
    generic = re.match(r"^(\w+)\[(.+)\]$", name)
    if generic:
        head, inner = generic.group(1), generic.group(2)
        if head == "List":
            return f"Vec<{_rust_type(inner, types)}>"
        if head == "Opt":
            return f"Option<{_rust_type(inner, types)}>"
        if head == "Map":
            k, v = _split_generic(inner)
            return f"std::collections::HashMap<{_rust_type(k, types)}, {_rust_type(v, types)}>"
        if head == "Result":
            ok, err = _split_generic(inner)
            return f"Result<{_rust_type(ok, types)}, {_rust_type(err, types)}>"
        spec = types.get(head)
        if spec and spec.get("kind") == "variant" and spec.get("params"):
            # issue #2471: an applied user generic variant is the enum's own
            # instantiation, `Mb[Int]` -> `Mb<i64>`
            args = _split_generic(inner)
            if len(args) == len(spec["params"]):
                rendered = ", ".join(_rust_type(a, types) for a in args)
                return f"{_ident(head, 'type name')}<{rendered}>"
    return "Value"


def _split_generic(inner: str) -> list[str]:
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


def _mangle(name: str, extra: "frozenset[str]" = frozenset()) -> str:
    """Rename a syntactically-valid identifier that collides with a *Rust*
    reserved word (`fn`, `impl`, `match`, `struct`, `move`, …) so a valid revl
    identifier that happens to be a Rust keyword emits and RUNS instead of
    crashing at emit (roadmap item 165).

    The scheme is the A3 append-`_` rename `src/revl/lower.py::_safe_name` (and
    `backends/java/emit.py::_fn_name`) already use for revl keywords. It is a
    pure function of the name, so the declaration site and every use site agree
    without a table, and it must ALSO be INJECTIVE: two distinct revl
    identifiers may never land on one Rust identifier.

    The naive "append `_` while the name is reserved" loop is pure but not
    injective: it sends `match` to `match_` and leaves the equally legal revl
    identifier `match_` alone, so both reach `match_`. Here that breaks loudly
    (rustc rejects the duplicate binding or the shadowed field), but the python
    tier silently CAPTURES on the same shape, so the rule is fixed identically
    on every tier rather than left to a downstream compiler CI does not run.

    The injective rule: escape a name iff the name OR any name reachable from
    it by dropping trailing `_` is reserved, and escape it by exactly ONE `_`.
    Names whose underscore-stripped root is reserved shift up one rung of the
    `kw`/`kw_`/`kw__` ladder (`match` -> `match_`, `match_` -> `match__`),
    which is injective; every other name is returned unchanged and can never
    equal a shifted name, because a shifted name's root is reserved and an
    unchanged name's root is not. The output is never itself reserved: no
    member of `_RUST_RESERVED` or `_EMITTER_RESERVED` ends in `_`. Only a name
    whose root is reserved can change, so no existing program that does not
    name a Rust keyword changes its emitted output.

    The same rename also covers `_EMITTER_RESERVED` (`ctx`/`config`/`root`/
    `plugin`, roadmap item 269): those names are reserved because the emitter's
    OWN scaffolding emits them as bare tokens (`|ctx, config|`, `self.ctx`), but
    a user record field or local of the same name is legitimate (selfhost/
    checker.rvl has a `ctx` field and a `ctx` local). Escaping the user name to
    `ctx_`, which the emitter never emits raw, moves it clear of the scaffolding
    rather than refusing the program, and keeps the reservation: the emitter's
    internal `ctx` still owns the bare `ctx` token.

    `extra` is an additional, position-specific reserved set folded into the
    same injective ladder (#552 B2): a type name passes `_RUST_TYPE_RESERVED`
    so `String` -> `String_` and `String_` -> `String__` stay distinct, while
    every other position passes the empty set and is unchanged."""
    root = name
    while root:
        if root in _RUST_RESERVED or root in _EMITTER_RESERVED or root in extra:
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


KEY_NAMESPACE_SEP = "::"
"""The lexeme separating a provision key's namespaces (docs/namespacing.md).
Re-declared here on purpose: a backend never imports the frontend."""


def _key_binding(key: str) -> str:
    """The local a qualified provision key is BOUND as, and the name a body's
    `req` node carries. A `req` IR node names `greeter` for the key
    `acme::greeter`; every registry/inject site names the whole key. Issue #1914."""
    return key.rsplit(KEY_NAMESPACE_SEP, 1)[-1] if KEY_NAMESPACE_SEP in key else key


def _host_key(key: str) -> str:
    """The HOST spelling of a provision key (issue #1914). A qualified key
    (`acme::greeter`) is a legal wiring identity but never a legal Rust
    identifier, so it is mangled here into one — and *only* here.

    The rule is INJECTIVE. With `_u` the escape for a literal underscore:

        _host_key(k) = k                                        if "::" not in k
        _host_key(k) = "__".join(p.replace("_", "_u")            otherwise
                                 for p in k.split("::"))

    Proof. (1) `p -> p.replace("_", "_u")` is injective: every `_` in the image
    is followed by the `u` it emitted, so reading an image left to right decodes
    `_u` back to `_` and no other `_` can appear. (2) No part's image ends in
    `_` and no image contains `__` (an escape always contributes `_u`), so
    splitting the image on `__` recovers the part list exactly. Hence `_host_key`
    is injective on qualified keys, and an unqualified key is returned unchanged.
    (3) A qualified image always contains `__` while an unqualified key is
    unchanged, so the only possible collision is a FLAT key that already spells
    a mangled qualified key — `a__b` beside `a::b`. `_check_host_keys` refuses
    exactly that pair, loudly, with a rename hint: the composition is
    unambiguous or it does not compile, never silently wrong.
    """
    if KEY_NAMESPACE_SEP not in key:
        return key
    return "__".join(part.replace("_", "_u") for part in key.split(KEY_NAMESPACE_SEP))


def _provide_local(key: str) -> str:
    """The identifier a provide body binds its boxed implementation to
    (`let <this>_box: Box<dyn Svc> = Box::new(<struct> { .. })`), issue #1914.

    An UNQUALIFIED key is used VERBATIM, exactly as before item 560: the binding
    is the key plus a `_box` suffix, which is a legal Rust identifier even when
    the key is itself a Rust keyword (`box` -> `box_box`), so routing it through
    `_ident`/`_mangle` would move every existing document's bytes for no reason.
    A qualified key (`acme::greeter`) is no identifier at all, so it takes
    `_host_key` — whose image always contains `__` and therefore can never be a
    Rust keyword, so this position needs no `_mangle` ladder."""
    return key if KEY_NAMESPACE_SEP not in key else _host_key(key)


def _check_host_keys(ir: dict) -> None:
    """Refuse the one collision `_host_key` cannot represent (see its proof):
    a flat key that already spells another key's host spelling. Every tier
    refuses it identically, so such a program is never emitted at all."""
    seen: dict[str, str] = {}
    for component in ir.get("components") or []:
        for table in ("provides", "requires", "routes", "isolate", "intercept"):
            for key in (component.get(table) or {}):
                host = _host_key(key)
                prior = seen.setdefault(host, key)
                if prior != key:
                    raise EmitError(
                        f"provision key {key!r} and {prior!r} both spell the "
                        f"Rust identifier {host!r} — rename one of them"
                    )


def _ident(name: object, role: str) -> str:
    if not isinstance(name, str) or not _IDENT_RE.match(name):
        raise EmitError(f"invalid {role} identifier: {name!r}")
    # A user type must not shadow a Rust prelude / cordis name the emitted
    # module spells as a bare token (#552 B2). Only the type-name position
    # reserves them; a field/local/param of the same spelling is left alone.
    # A module-level `fn`/extern is a VALUE name, so it takes the prelude
    # CONSTRUCTOR set instead (issue #3159).
    if role == "type name":
        extra = _RUST_TYPE_RESERVED
    elif role in ("function name", "extern name"):
        extra = _RUST_VALUE_RESERVED
    else:
        extra = frozenset()
    if role in _RUST_VALUE_ROLES and _in_revl_namespace(name):
        # the emitter's own `revl_*`/`REVL_*` helpers must stay reachable bare
        return name + "_"
    return _mangle(name, extra)


def _svc(name: str) -> str:
    """A service's TRAIT identifier. A service is a Rust type (`pub trait S`,
    `Box<dyn S>`), so it takes the type-name reservation: a service named
    `Box` must not shadow `std::boxed::Box` in `Box<dyn Box>` (issue #1920).
    Only the type positions move; the service's NAME stays the surface
    spelling in every string the bridge and the runner key on."""
    return _ident(name, "type name")


def _snake(name: str) -> str:
    out = []
    for i, ch in enumerate(name):
        if ch.isupper() and i > 0 and (name[i - 1].islower() or name[i - 1].isdigit()):
            out.append("_")
        out.append(ch.lower())
    return "".join(out)


def _snake_fn(name: str) -> str:
    """The module-level plugin function name for a component: `_snake` re-run
    through `_mangle` so a component whose snake-case form is a Rust keyword
    (`Loop` -> `loop`, `Type` -> `type`) emits `pub fn loop_()` and is called as
    `loop_()`, not the `pub fn loop()` rustc rejects (#552 B2). The string
    LOOKUP key (`plugin_by_name`, `_revl_load`, `_revl_isolate_ctx`) stays the
    raw `_snake` value — the logical component name — so only the emitted
    identifier moves, and the `pub fn` definition and every call site pass
    through here and stay consistent."""
    return _mangle(_snake(name))


def _camel(name: str) -> str:
    return "".join(part.capitalize() for part in name.split("_"))


def _string(value) -> str:
    """A Rust double-quoted string literal, escaped *from code points*.

    The IR stores a `Str` literal as Unicode scalar values (docs/strings.md).
    Rust source is UTF-8 and spells a non-ASCII scalar as `\\u{XXXX}` — it
    rejects the lone-surrogate `\\uXXXX` escapes `json.dumps` emits, which is
    why every non-ASCII literal used to fail to compile on this tier.

    One escape dialect for the whole function: a non-`str` input (the list of
    requirement names behind `Inject::new([...])`) is serialized structurally,
    with every string element escaped through the same code-point path. The
    old `json.dumps` fallback is gone — byte-stability is never grounds for a
    dual code path (docs/conformance.md, "Golden policy").
    """
    if isinstance(value, list):
        return "[" + ", ".join(_string(item) for item in value) + "]"
    if not isinstance(value, str):
        raise EmitError(f"cannot serialize {type(value).__name__} as a Rust "
                        f"string literal: {value!r}")
    out = ['"']
    for ch in value:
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
        elif cp >= 0x80 and ch.isprintable():
            # Rust source is UTF-8, so a printable non-ASCII scalar can appear
            # literally inside a `"..."` string. Emitting it literally (rather
            # than `\u{XXXX}`) keeps the literal free of braces, which is what
            # makes it safe in a format-macro position: an `assert!`/`format!`
            # argument re-scans the string's *value* for `{...}`, and a
            # `\u{2014}` that reaches such a position (directly, or after a
            # second escaping pass has turned it into a literal `\u{2014}` in
            # the source) is read as `{2014}` -> "invalid reference to
            # positional argument 2014". The literal form has no brace to
            # collide, and the fix is position-independent. `\u{...}` is
            # reserved below for the lone-surrogate / unprintable case, which
            # cannot appear literally in UTF-8 source. (item 135, finding #35)
            out.append(ch)
        else:
            out.append("\\u{%x}" % cp)
    out.append('"')
    return "".join(out)


def _escape_format_braces(text: str) -> str:
    """Double every literal `{`/`}` in *text* so it survives as the FIRST
    (format-string) argument of `assert!`/`format!`/`panic!` -- Rust's
    format macros scan that argument's *value* for `{...}` placeholders, and
    an un-doubled brace in interpolated text (a test name, a field value, ...)
    either collides with a real placeholder or -- as finding #35 found for a
    `\\u{XXXX}` escape landing there -- is misread as one outright. `_string`
    itself must NOT double braces: most of its callers hand its output to a
    plain (non-format) position -- `.expect(&str)`, a function argument, a
    struct field -- where a doubled brace would show up VERBATIM, wrong in
    the opposite direction. Braces are doubled here, on the raw text, before
    the one `_string` call that renders it, exactly like the interpolated-
    template text in `_v3_interp`/`_format` already do (item 135, finding
    #35)."""
    return text.replace("{", "{{").replace("}", "}}")


def _rust_v3_lit(node: dict) -> str:
    """v3 literal: strings are owned `String` (revl `Str` is `String`)."""
    value = node.get("value")
    if value is None:
        return "None"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return f"String::from({_string(value)})"
    if isinstance(value, int):
        return f"{value}i64"
    if isinstance(value, float):
        return f"{_finite_float(value)}f64"
    raise EmitError(f"unsupported literal node: {node!r}")


def _v3_borrowed_str_lit(node: object) -> str | None:
    """The bare `&'static str` rendering of a `Str` literal node, else None.

    `_rust_v3_lit` renders every `Str` literal as an owned `String::from(..)`,
    which is right for a slot that STORES the string and pure waste for one
    that only READS it: the heap copy is taken, looked at once and dropped.
    Item 437(b) measured 2,223 such sites in the 13,891 lines emitted for the
    self-host stages, 57% of every `String::from` the emitter writes.

    This is the read-only rendering. It is only ever substituted where the slot
    is known to accept a `&str` (`_STR_READONLY_ARG_BUILTINS` argument slots and
    the `==`/`!=` operands handled by `_v3_str_eq_borrow`); everywhere else the
    owned form still applies, because a `&'static str` in an owned slot is a
    type error, not a slower program.
    """
    if isinstance(node, dict) and node.get("kind") == "lit":
        value = node.get("value")
        if isinstance(value, str):
            return _string(value)
    return None


def _default_for_rust_type(ftype: str) -> str:
    """Return a conservative Rust default expression for a config field type."""
    if ftype == "String":
        return "String::new()"
    if ftype == "i64":
        return "0i64"
    if ftype == "i32":
        return "0i32"
    if ftype == "f64":
        return "0f64"
    if ftype == "bool":
        return "false"
    if ftype == "Vec<u8>":
        return "Vec::new()"
    if ftype == "()":
        return "()"
    return "Default::default()"


def _config_default_lit(value: object, ftype: str) -> str:
    """Render an IR config default (or a type fallback) as a Rust expression."""
    if value is None:
        return _default_for_rust_type(ftype)
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return f"String::from({_string(value)})"
    if isinstance(value, int):
        return f"{value}i64"
    if isinstance(value, float):
        return f"{value}f64"
    raise EmitError(f"unsupported config default value: {value!r}")


def _intercept_json_type(value, base: str, defs: list[str], type_names: dict, counter: list[int]) -> str:
    """Return a concrete Rust type for an intercept metadata value.

    Dictionaries become generated `struct`s (preserving field names) because
    cordis-rs has no serde_json dependency; lists become `Vec<T>`. The generated
    definitions are appended to `defs` so they can be emitted once.
    """
    if isinstance(value, dict):
        if id(value) in type_names:
            return type_names[id(value)]
        counter[0] += 1
        name = f"{base}Intercept{counter[0]}"
        type_names[id(value)] = name
        lines = ["#[derive(Clone)]", f"struct {name} {{"]
        for key, item in value.items():
            field = _ident(key, "intercept field")
            field_type = _intercept_json_type(item, name, defs, type_names, counter)
            lines.append(f"    {field}: {field_type},")
        lines.append("}")
        defs.extend(lines)
        defs.append("")
        return name
    if isinstance(value, list):
        if not value:
            return "Vec<()>"
        item_type = _intercept_json_type(value[0], base, defs, type_names, counter)
        for item in value[1:]:
            if _intercept_json_type(item, base, defs, type_names, counter) != item_type:
                raise EmitError("heterogeneous intercept metadata arrays are not supported")
        return f"Vec<{item_type}>"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, int):
        return "i64"
    if isinstance(value, float):
        return "f64"
    if value is None:
        return "()"
    if isinstance(value, str):
        return "String"
    raise EmitError(f"unsupported intercept metadata value: {value!r}")


def _intercept_json_lit(value, base: str, defs: list[str], type_names: dict, counter: list[int]) -> str:
    if isinstance(value, dict):
        name = _intercept_json_type(value, base, defs, type_names, counter)
        fields = ", ".join(
            f"{_ident(k, 'intercept field')}: {_intercept_json_lit(v, base, defs, type_names, counter)}"
            for k, v in value.items()
        )
        return f"{name} {{ {fields} }}"
    if isinstance(value, list):
        items = ", ".join(
            _intercept_json_lit(item, base, defs, type_names, counter) for item in value
        )
        return f"vec![{items}]"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return f"{value}i64"
    if isinstance(value, float):
        return f"{value}f64"
    if value is None:
        return "()"
    if isinstance(value, str):
        return f"String::from({_string(value)})"
    raise EmitError(f"unsupported intercept metadata value: {value!r}")


# ---------------------------------------------------------------------------
# item 243 Slice 2b (rust): the witnessed-effects three-entry-kind teardown
# loop. docs/design/teardown-contract.md is authoritative; the runtime
# mechanism is `_revl_teardown_preamble` below. This block only DETECTS
# whether a component needs that mechanism, so a program using neither a
# `witnessed` extern nor `emit ... compensate` emits byte-identically to
# before this slice (mirrors backends/python/emit.py's `self.witnessed` gate).
# ---------------------------------------------------------------------------


def _step_is_witnessed_effect(step: dict, witnessed: dict) -> bool:
    """Is this an `effect`/`let-effect` step whose acquisition calls a
    `witnessed` extern? Mirrors `backends/python/emit.py`'s
    `_witnessed_extern` name-match (the checker refuses a witnessed call
    anywhere else, so this is the only shape a component body carries one
    in)."""
    if not witnessed or step.get("step") not in ("effect", "let-effect"):
        return False
    acquire = step.get("acquire")
    return (isinstance(acquire, dict) and acquire.get("kind") == "fn"
            and acquire.get("name") in witnessed)


def _body_has_witnessed(steps: list | None, witnessed: dict) -> bool:
    for step in steps or []:
        if _step_is_witnessed_effect(step, witnessed):
            return True
        if step.get("step") == "if":
            if (_body_has_witnessed(step.get("then"), witnessed)
                    or _body_has_witnessed(step.get("else"), witnessed)):
                return True
    return False


def _compensated_table(externs: list) -> dict:
    """item 254 (issue #1592): emission externs that DECLARE their own
    `compensate`, by name. Every `emit` of one registers that compensation, at
    whatever site the emit sits. Mirrors backends/python/emit.py's
    `_ComponentEmitter.compensated`; empty for a document with no such extern,
    so its emission stays byte-identical."""
    return {ext["name"]: ext for ext in externs
            if ext.get("class") == "emission" and ext.get("compensate") is not None}


def _as_fn_call(node):
    """An extern's declared slot is lowered in the pure-expression dialect
    (`{"kind": "call", "callee": {"kind": "var", ...}}`). Re-spell a bare named
    call as the component-site `fn` node the component renderer reads.
    Anything else is returned as is."""
    if isinstance(node, dict) and node.get("kind") == "call" and "method" not in node:
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            return {"kind": "fn", "name": callee.get("name"),
                    "args": list(node.get("args") or [])}
    return node


def _emit_compensations(step: dict, compensated: dict | None) -> list:
    """The compensation an `emit` step registers: one per crossing (issue
    #1902). A site-spelled `compensate` clause REPLACES the emitted extern's
    own declared one (item 254, issue #1592); the declared one is the default
    only when the site spells none. The rule the py reference keeps. An extern
    is matched as a `fn`-kind call naming it."""
    if step.get("compensate") is not None:
        return [step["compensate"]]
    expr = step.get("expr")
    if compensated and isinstance(expr, dict) and expr.get("kind") == "fn":
        ext = compensated.get(expr.get("name"))
        if ext is not None:
            return [_as_fn_call(ext["compensate"])]
    return []


def _reaches_declared(node, compensated: dict | None) -> bool:
    """Whether any `fn` call in *node* (an IR subtree) names an extern that
    declares its own `compensate` (issue #1592)."""
    if not compensated:
        return False
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in compensated:
            return True
        return any(_reaches_declared(v, compensated) for v in node.values())
    if isinstance(node, list):
        return any(_reaches_declared(v, compensated) for v in node)
    return False


def _declared_call(node: dict, call: str, ctx) -> str:
    """A call to an extern that declares its own `compensate`, anywhere in a
    provide method other than the `emit` statement that registers it itself (a
    `let`, a `return`, an argument, a nested operand, an `if` or loop arm;
    issue #1592, the positions of #1511). It renders as a block expression: the
    call runs first, then the offset is registered on the activation's
    accumulator exactly as a method-body `emit` statement registers it, and the
    block yields the call's value."""
    if not ctx.declared_ctx or node is ctx.declared_skip:
        return call
    ext = ctx.compensated.get(node.get("name"))
    if _is_ui_crossing(node, ctx):
        # issue #1369: a computer-use crossing in a value position
        comp = "None"
        if ext is not None:
            comp_node = _as_fn_call(ext["compensate"])
            comp = _ui_comp(ctx.declared_label, comp_node, _render_expr(comp_node, ctx, {}))
        return _ui_cross(ctx, node, call, comp)
    if ext is None:
        return call
    offset = _render_expr(_as_fn_call(ext["compensate"]), ctx, {})
    owner = ctx.declared_ctx
    label = _string(ctx.declared_label)
    if ctx.ui_scope:
        # issue #1369: inside a UI scope the offset is the scope's until the
        # call returns
        comp = _ui_comp(ctx.declared_label, _as_fn_call(ext["compensate"]), offset)
        return f"{{ let _revl_dv = {call}; {ctx.ui_scope}.register(\"\", {comp}); _revl_dv }}"
    return (f"{{ let _revl_dv = {call}; "
            f"let _revl_state = revl_teardown_of(&{owner}); "
            f"let _revl_call: Box<dyn FnOnce() + Send> = Box::new(move || {{ let _ = {offset}; }}); "
            f"let _ = {owner}.effect({label}, move || {{ "
            f"if !_revl_state.committed.load(std::sync::atomic::Ordering::Acquire) {{ "
            f"_revl_state.phase2.lock().unwrap().push("
            f"RevlPendingCompensation {{ label: {label}.to_string(), call: _revl_call }}); }} "
            f"Ok(()) }}); _revl_dv }}")


def _body_has_compensation(steps: list | None, compensated: dict | None = None) -> bool:
    for step in steps or []:
        if step.get("step") == "emit" and _emit_compensations(step, compensated):
            return True
        # a timer firing that emits an extern declaring its own `compensate`
        # registers it onto the activation's accumulator (issue #1592)
        if step.get("step") == "timer" and any(
                _emit_compensations(em, compensated) for em in step.get("body") or []):
            return True
        if step.get("step") == "if":
            if (_body_has_compensation(step.get("then"), compensated)
                    or _body_has_compensation(step.get("else"), compensated)):
                return True
    return False


def _method_bodies_have_compensation(component: dict, compensated: dict | None = None) -> bool:
    for step in component.get("body") or []:
        if step.get("step") != "provide":
            continue
        for method in step.get("methods") or []:
            if _body_has_compensation(method.get("body"), compensated):
                return True
            # a call to such an extern in a value position (issue #1592)
            if _reaches_declared(method.get("body"), compensated):
                return True
    return False


def _method_bodies_have_witnessed(component: dict, witnessed: dict) -> bool:
    """item 324: does any PROVIDE-METHOD body carry a witnessed effect (a
    per-tool-call fs mutation)? The per-tool-call H1 gate: unlike a witnessed
    effect in the ACTIVATION body (which `revl_teardown_begin` already sees),
    one that fires from a method registers its transactional inverse into the
    enclosing component's activation frame LATER, per request — the component
    still needs the `RevlTeardown` accumulator built at activation so
    `revl_teardown_of` can recover it. Mirrors `_method_bodies_have_compensation`
    above (the method-body compensation case Slice 2b already handled)."""
    for step in component.get("body") or []:
        if step.get("step") != "provide":
            continue
        for method in step.get("methods") or []:
            if _body_has_witnessed(method.get("body"), witnessed):
                return True
    return False


def _component_needs_teardown(component: dict, witnessed: dict,
                              compensated: dict | None = None) -> bool:
    body = component.get("body") or []
    return (_body_has_witnessed(body, witnessed)
            or _body_has_compensation(body, compensated)
            or _method_bodies_have_compensation(component, compensated)
            or _method_bodies_have_witnessed(component, witnessed)
            or _component_ui_scoped(component))


# item 322 Slice 2: record mode. When True, a witnessed transactional step also
# writes a durable discharge-descriptor to the rust WAL sink
# (revl_record_transactional) and the recording preamble is emitted. Default
# False -> byte-identical output (every existing golden is the guard). Mirrors
# backends/go/emit.py's `_RECORD_MODE`.
_RECORD_MODE = False

# issue #2345: whether this emission carries the WAL sink (`_revl_record_preamble`).
# Set by `_emit_components` before any component factory is emitted, so each
# factory can open the sink eagerly. Reset per emit.
_RECORD_SINK = False

# issue #1369 (item 522 slice 3): the document's computer-use externs, by name,
# and its provide methods that run in a UI scope, keyed by
# `(component, key, method)`. Set per `emit()` from `_ui_transaction_facts`
# and restored after; both empty for a document with no computer-use extern,
# which then emits byte-identically.
_UI_EXTERNS: dict = {}
_UI_SCOPES: dict = {}

# The placeholder a confidential witness is written as in the durable WAL. Must
# equal `revl.taint.REDACTED_SECRET` / `confidential.REDACTED`: it is part of the
# log's on-disk contract, and `revl recover` reads it back to refuse a replay it
# cannot honestly perform (src/revl/recovery.py `_has_redacted_arg`) rather than
# addressing the wrong referent and reporting the miss as a clean rollback.
_REDACTED_SECRET = "<redacted:secret>"


# ---- declared Secret[T] confidentiality (item 421 F6, the rust half) ---------
#
# The rust tier carried only the EMIT-TIME `_REDACTED_SECRET` witness redaction
# (the `secret_witness` referent written into the WAL). It had no RUNTIME
# registry: nothing that funnels arbitrary host-written free-form text through
# redaction, so a driver error, a panic message, or any host string that quotes
# a held credential reached this tier's trace verbatim.
#
# Same mechanism as backends/go/emit.py's `revlMarkSecret` block and
# backends/java/emit.py's `revlMarkSecret`/`revlRedactText`: the emitted program
# registers the declared value itself, at every end the IR still carries after
# taint.py strips the qualifier (`config[i]["secret"]` at the head of the plugin
# closure, the one door every load goes through; `params[i]["secret"]` at the
# head of a provide method; `secret_return` around an extern), and every
# free-form runtime sink this tier keeps — the host trace `revl_stream_record`
# gathers, the WAL descriptor arguments under `--record`, and (item 421 F6(c))
# the channels the RUNNER writes itself — funnels through `revl_redact_text`. A
# composition that declares no `Secret[T]` carries none of this and is
# byte-identical to before (`_SECRET_MODE`).
#
# rust (native) has no reflection, so there is nothing to bind the way java
# binds its runners to the container reflectively: the registry is a
# process-global the emitted code populates directly at each declared end, and
# the emitted runtime sinks read through it in-line. That is the same shape the
# go tier uses (`hostRecord` scrubs at the one choke point), on rust's runtime.
#
# The registry itself is NOT emitted. It is a fixed part of the runner crate —
# `backends/rust/placement_runner/src/confidential.rs` — because the runner's
# own console channels (`load`, `serve`, `probe`, the boot failure) are written
# by the runner and pass through no emitted sink, so a registry living only in
# the generated module would leave those printers with nothing to consult. In
# secret mode the generated module imports the file with a glob and both halves
# share one process-global registry; in a marking-free placement no import is
# emitted at all.

# The import the generated module carries in `_SECRET_MODE`. It is a glob, so a
# registry entry added for one declared end is in scope for every other without
# a second edit here, and `use ...::*` is exempt from the unused-import lint when
# a document declares a marking whose sinks happen not to name it.
_SECRET_IMPORT = "use crate::confidential::*;"


# True while emitting a document that declares a `Secret[T]` anywhere the
# emitter can see it: a service-method parameter, an extern return, or a
# component config field. Off by default, so a secret-free document emits
# byte-identically (the golden oracle and the selfhost mirror).
_SECRET_MODE = False


def _declares_secret(ir: dict) -> bool:
    """Does this IR carry a surviving `Secret[T]` marking?

    `taint.py` strips the qualifier before lowering, so the markings ARE the
    declaration: `params[i]["secret"]` on a service method (the receiver),
    `secret_return` on an extern (the origin) and `secret` on a config field.
    Same predicate as backends/go/emit.py's `_declares_secret`.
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


def _emit_secret_registry() -> list[str]:
    """The registry import, emitted into the crate once, only in `_SECRET_MODE`.

    The registry itself is `backends/rust/placement_runner/src/confidential.rs`
    (see the block above): the runner's console channels need the same
    process-global the emitted sinks read, so the emitted module imports it
    rather than carrying its own copy. A marking-free document emits nothing.
    """
    return [_SECRET_IMPORT]


def _secret_config_fields(config_fields: list) -> list[tuple[str, object]]:
    """The config fields the plugin closure registers at load, as (rust name,
    declared type) pairs -- the type picks the door the registration goes
    through (see `_secret_mark_call`)."""
    if not _SECRET_MODE:
        return []
    return [(_ident(f.get("name"), "config field"), f.get("type"))
            for f in config_fields if isinstance(f, dict) and f.get("secret")]


# The declared `Secret[T]` types that lower to a Rust type implementing
# `std::fmt::Display`. Everything else -- `Bytes` -> `Vec<u8>`, `List[Str]` ->
# `Vec<String>`, `Map[K,V]`, a record, an unresolvable name -> cordis `Value` --
# has no `Display`, so its door takes the `Debug`/encoder pair instead (item 421
# F6(f)). Kept as a table rather than a `_rust_type` lookup because the call has
# to be chosen at the door, where the declared surface name is what is in hand.
_SECRET_DISPLAY_TYPES = frozenset({"Str", "Int", "Int32", "Float", "Bool"})


# The declared `Secret[T]` heads the emit-time leaf walk (item 421 F6(i)) can
# decompose. A head outside this set, an unresolvable name, or a cordis `Value`
# leaves the container face as the whole coverage.
_SECRET_WALK_HEADS = frozenset({"List", "Opt", "Map", "Result"})


def _secret_face_lines(declared: object, expr: str, types: dict,
                       depth: int = 0,
                       path: frozenset[str] = frozenset()) -> list[str]:
    """The statements registering every LEAF reachable inside `expr`, which is
    declared `declared`.

    item 421 F6(i): a container's own `Debug` face is not the whole coverage.
    `revl_redact_text` matches an EXACT needle, so a sink that writes one
    element of a registered container (`stream.emit(leaves[0])`) crosses
    verbatim. The go tier closes this at RUNTIME with `revlRegisterValue`'s
    reflect walk; rust has no reflection, so the walk is resolved HERE, at the
    door, where the declared surface type is in hand. Each leaf is registered
    through the door its OWN declared type takes, so a leaf carries exactly the
    faces the scalar doors already register.

    `[]` means this walk cannot decompose the shape, which leaves the caller's
    container face as the whole coverage.

    item 421 F6(o): the walk is bounded by the PATH of declared types it is on,
    not by a depth. It used to stop at `levels > 8`, and a depth cap is a
    confidentiality regression in exactly the walk that exists to prevent one:
    it terminates the recursion, but it also stops REGISTERING, so the leaves of
    any declared shape nested deeper than the cap were never registered as their
    own text and crossed verbatim in every sink `revl_redact_text` covers. A
    declared type that re-enters itself is the only shape with no base case
    (`type Node = { next: Opt[Node] }`, item 421 F6(j)), and a path set catches
    exactly that while leaving every legal shape's leaves registered at any
    depth. `path` is per-branch, so a type reached twice as siblings is walked
    twice -- only re-entry on ONE path is a cycle. `depth` stays the
    indentation/leaf-name counter so non-recursive output is unchanged.

    item 421 F6(p): a declared VARIANT is decomposed by its cases, the way a
    record is decomposed by its fields. The walk covered the four generic heads
    and `record` and stopped there, so `Secret[Step]` for
    `type Step = Final(Str) | Retry` registered the container's own `Debug` face
    and nothing else -- and the plainest thing an author writes with an ADT is
    one case's payload (`match step { Step::Final(v) => sink(v) }`), which is a
    different string and crossed every funnelled sink verbatim. That is F6(i)'s
    shape exactly, on the one declared shape F6(i) left out: go's reflect walk
    reaches the payload through the emitted `StepFinal{Value: ..}` struct and
    py's `_members` reaches it through the case class's `__slots__`, so rust was
    again the tier whose registry stopped short."""
    if not isinstance(declared, str) or not declared:
        return []
    if declared in path:
        return []
    path = path | {declared}
    pad = "    " * depth
    if declared in _SECRET_DISPLAY_TYPES:
        return [f"{pad}revl_mark_secret(&{expr});"]
    if declared == "Bytes":
        return [f"{pad}revl_mark_secret_bytes(&{expr});"]
    spec = types.get(declared) if isinstance(types, dict) else None
    if isinstance(spec, dict) and spec.get("kind") == "record":
        lines: list[str] = []
        for field, ftype in (spec.get("fields") or {}).items():
            lines += _secret_face_lines(
                ftype, f"{expr}.{_ident(field, 'record field')}", types, depth,
                path)
        return lines
    if isinstance(spec, dict) and spec.get("kind") == "variant":
        # item 421 F6(p): a CASE PAYLOAD is a leaf the walk has to reach, and
        # the arm is the only way in. A nullary case carries nothing and a
        # re-entrant payload is caught by `path`; both fall to the `_` arm,
        # which is also what keeps the `match` exhaustive. The arm binds
        # through `match &{expr}` rather than `match {expr}` so an OWNED
        # scrutinee (the origin door's `let _revl_v = ...`, which the walk must
        # leave intact to return) is borrowed, not moved.
        enum = _ident(declared, "type name")
        name = f"_revl_leaf{depth}"
        arms: list[str] = []
        for case in spec.get("cases") or []:
            payload = case.get("payload")
            if not isinstance(payload, str) or not payload:
                continue
            body = _secret_face_lines(payload, name, types, depth + 2, path)
            if not body:
                continue
            # the case name is mangled at the DEFINITION (`_emit_types`), so
            # the pattern has to mangle it the same way to name a real variant
            cname = _ident(case.get("name"), "case name")
            arms += ([f"{pad}    {enum}::{cname}({name}) => {{"]
                     + body + [f"{pad}    }}"])
        if not arms:
            return []
        return ([f"{pad}match &{expr} {{"] + arms
                + [f"{pad}    _ => {{}}", f"{pad}}}"])
    generic = re.match(r"^(\w+)\[(.+)\]$", declared)
    if generic and generic.group(1) in _SECRET_WALK_HEADS:
        head, inner = generic.group(1), generic.group(2)
        name = f"_revl_leaf{depth}"
        if head == "Map":
            # A map's KEYS are the caller's data, exactly as confidential as the
            # values they map to: a key the author chose at the call site is not
            # a field name they wrote in a type. `_needles` and
            # `revlRegisterValue` keep the same rule. The record case -- whose
            # KEYS genuinely are field names -- is the `record` branch above,
            # which walks the declared fields and so never sees them.
            key_ty, val_ty = _split_generic(inner)[0], _split_generic(inner)[-1]
            lines: list[str] = []
            for ty, accessor in ((key_ty, "keys"), (val_ty, "values")):
                body = _secret_face_lines(ty, name, types, depth + 1, path)
                if body:
                    lines += ([f"{pad}for {name} in {expr}.{accessor}() {{"]
                              + body + [f"{pad}}}"])
            return lines
        elif head == "Result":
            ok, err = _split_generic(inner)
            ok_lines = _secret_face_lines(ok, name, types, depth + 2,
                                          path)
            err_lines = _secret_face_lines(err, name, types, depth + 2,
                                           path)
            if not ok_lines and not err_lines:
                return []
            return ([f"{pad}match {expr}.as_ref() {{",
                     f"{pad}    Ok({name if ok_lines else '_'}) => {{"]
                    + ok_lines
                    + [f"{pad}    }}",
                       f"{pad}    Err({name if err_lines else '_'}) => {{"]
                    + err_lines
                    + [f"{pad}    }}",
                       f"{pad}}}"])
        elif head == "Opt":
            opener, closer = f"if let Some({name}) = {expr}.as_ref() {{", "}"
        else:
            opener, closer = f"for {name} in {expr}.iter() {{", "}"
        body = _secret_face_lines(inner, name, types, depth + 1, path)
        if not body:
            return []
        return [opener] + body + [f"{pad}{closer}"]
    return []


def _secret_mark_call(declared: object, arg: str, tail: str = "",
                      types: dict | None = None) -> str:
    """The registration a `Secret[T]` mark door emits, chosen by declared type.

    A shape the emit-time walk can decompose registers its container face AND
    every reachable leaf (item 421 F6(i)). The walk is flattened onto one line
    so the call stays valid both standalone and inlined into a method head."""
    if declared in _SECRET_DISPLAY_TYPES:
        return f"revl_mark_secret(&{arg});{tail}"
    if declared == "Bytes":
        return f"revl_mark_secret_bytes(&{arg});{tail}"
    call = f"revl_mark_secret_encoded(&{arg});"
    walk = _secret_face_lines(declared, arg, types or {})
    if not walk:
        return f"{call}{tail}"
    return f"{call} " + " ".join(line.strip() for line in walk) + tail


def _secret_result_lines(declared: object, arg: str,
                         types: dict | None = None) -> list[str]:
    """The body lines of a `Secret[T]` return door: the value registered, then
    returned.

    The container door binds the value first so every reachable leaf can be
    registered before it is handed back (item 421 F6(i)); the scalar and
    `Bytes` doors stay single expressions, where the value IS the leaf."""
    if declared in _SECRET_DISPLAY_TYPES:
        return [f"revl_secret_result({arg})"]
    if declared == "Bytes":
        return [f"revl_secret_result_bytes({arg})"]
    walk = _secret_face_lines(declared, "_revl_v", types or {})
    if not walk:
        return [f"revl_secret_result_encoded({arg})"]
    return ([f"let _revl_v = {arg};",
             'revl_remember_secret(format!("{:?}", _revl_v));']
            + [line.strip() for line in walk]
            + ["_revl_v"])


def _secret_config_mark(config_fields: list, indent: int,
                        types: dict | None = None) -> list[str]:
    """item 421 F6, the config half: a `Secret[T]` config field is registered at
    the head of the plugin closure, the one door every load goes through (the go
    tier does the same at `Load<Comp>`). The value is read off the applied
    `config` local, so the registration sits once, after config application."""
    secret = _secret_config_fields(config_fields)
    if not secret:
        return []
    pad = "    " * indent
    return [f"{pad}{_secret_mark_call(t, f'config.{f}', types=types)}"
            for f, t in secret]


def _secret_method_params(env: "_Env", key: str, mname: str,
                          params: list) -> list[tuple[str, object]]:
    """The parameters a provide method registers at its head, as (rust name,
    declared type) pairs: the positions the service declared `Secret[T]`, read
    off the same `params[i]["secret"]` stamp the py, ts, go and java emitters
    read. Empty outside `_SECRET_MODE`."""
    if not _SECRET_MODE:
        return []
    service = env.provides[key]
    declared = env.services[service]["methods"].get(mname, {}).get("params", [])
    secret = {mp["name"]: mp.get("type")
              for mp in declared if isinstance(mp, dict) and mp.get("secret")}
    return [(p, secret[p]) for p in params if p in secret]


def _witnessed_extern_for(env: "_Env", acquire: object) -> dict | None:
    """The witnessed extern descriptor a step's acquisition calls, or None.
    Mirrors `backends/python/emit.py::_ComponentEmitter._witnessed_extern`."""
    if not env.witnessed or not isinstance(acquire, dict):
        return None
    if acquire.get("kind") != "fn":
        return None
    return env.witnessed.get(acquire.get("name"))


class _Env:
    """Per-component lowering context."""

    def __init__(
        self,
        component: dict,
        services: dict,
        types: dict | None = None,
        functions: list | None = None,
        externs: list | None = None,
        components: list | None = None,
    ):
        self.component = component
        self.services = services
        self.name = component["name"]
        # issue #1914: the RAW wiring tables keep the qualified key (what the
        # compiler compares, what `isolate`/`intercept`/`routes` name, and what
        # the runtime registry is keyed by); `reqs` is keyed by the BINDING a
        # body's `req` node carries, with `req_keys` recovering the key a Rust
        # identifier is built from.
        self.requires_raw: dict[str, str] = dict(component.get("requires") or {})
        self.provides_raw: dict[str, str] = dict(component.get("provides") or {})
        self.reqs: dict[str, str] = {
            _key_binding(key): service for key, service in self.requires_raw.items()
        }
        self.req_keys: dict[str, str] = {
            _key_binding(key): key for key in self.requires_raw
        }
        self.provides: dict[str, str] = dict(self.provides_raw)
        # item 167: routed requires (item 162's `routes` IR) — a required key
        # bound across N named realms with a strategy. Its handle is a router
        # struct (re-resolving live workers per call), not a single `ctx.require`.
        self.routes: dict[str, dict] = dict(component.get("routes") or {})
        # a body reference names a requirement by its binding, `routes` by its
        # wiring key (issue #1914)
        self.route_of: dict[str, str] = {_key_binding(key): key for key in self.routes}
        self.types: dict = types or {}
        self.functions: list = functions or []
        self.externs: list = externs or []
        # Every component in the document, so a `spawn` acquisition can resolve
        # its target template's config shape (whether it takes a typed
        # `<Comp>Config` or unit `()`), which the shared expression renderer
        # needs to build the plug-time config value.
        self.components: list = components or []
        self._v3_ctx: _V3Ctx | None = None
        # Per-component counter for unique timer local names (item 57).
        self.timer_counter = 0
        # Per-component counter for unique witnessed-step temp names (item 243).
        self.wit_counter = 0
        # Per-component counter for unique typed-event contract local names
        # (item 130 Slice 5): two `on … as` handlers in one component must not
        # collide on the contract/scratch bindings.
        self.stream_iter_counter = 0
        # Activation-body `let`/`let-effect` bind names seen so far, in source
        # order — so a later `emit ... compensate` closure knows which of the
        # names it references are local Arc-wrapped bindings that need a
        # `.clone()` before the `move` closure captures them (item 247 / the
        # teardown-contract two-phase abort). Populated by `_emit_step` as it
        # walks the body.
        self.activation_binds: list[str] = []
        # item 243 (docs/design/243-witnessed-externs.md): witnessed externs by
        # name, so an activation-body call site can be recognised as a
        # transactional effect and register its DECLARED inverse (not a
        # site-spelled one) into the teardown accumulator. Absent/empty for
        # every program that uses no witnessed extern, so their emission stays
        # byte-identical (mirrors backends/python/emit.py's `self.witnessed`).
        self.witnessed: dict[str, dict] = {
            ext["name"]: ext for ext in self.externs
            if ext.get("class") == "witnessed"
        }
        # docs/design/teardown-contract.md: does this component need the
        # per-activation teardown accumulator (RevlTeardown) at all? True iff
        # it registers at least one `transactional` (witnessed) or
        # `compensation` (`emit ... compensate`, activation- or method-body)
        # entry. Gated so a program using neither emits byte-identically to
        # before this slice.
        # item 254 (issue #1592): emission externs that declare their own
        # `compensate`; every emit of one registers it (see `_emit_compensations`).
        self.compensated: dict[str, dict] = _compensated_table(self.externs)
        self.needs_teardown: bool = _component_needs_teardown(
            component, self.witnessed, self.compensated)

    def v3_ctx(self) -> _V3Ctx:
        if self._v3_ctx is None:
            self._v3_ctx = _V3Ctx(self.types, self.functions, self.externs,
                                  self.components)
        return self._v3_ctx


def _expr(node: dict, env: _Env, rename: dict[str, str] | None = None) -> str:
    """Lower a component-body expression via the single Rust expression renderer.

    Component bodies carry a per-scope ``rename`` map (``pool`` -> ``self.pool``
    for captured effects/requirements); the shared type table lives on
    ``env.v3_ctx()``. Both are handed to ``_render_expr``, which is the one
    function that lowers every IR expression kind on this tier.
    """
    return _render_expr(node, env.v3_ctx(), rename or {})


def _format(template: str, args: list[str]) -> str:
    # IR format templates use `$0`/`$1` placeholders and `$$` for a literal `$`
    # (A4). Map them onto Rust `format!` `{0}`/`{1}`. Literal text must have
    # its braces doubled or `format!` reads them as (invalid) format specs.
    def literal(text: list[str]) -> str:
        return "".join(text).replace("{", "{{").replace("}", "}}")

    pieces, i, buf = [], 0, []
    while i < len(template):
        ch = template[i]
        if ch == "$":
            if template[i : i + 2] == "$$":
                buf.append("$")
                i += 2
                continue
            j = i + 1
            while j < len(template) and template[j].isdigit():
                j += 1
            if j > i + 1:
                pieces.append(literal(buf) + "{" + template[i + 1 : j] + "}")
                buf = []
                i = j
                continue
        buf.append(ch)
        i += 1
    pieces.append(literal(buf))
    return f"format!({_string(''.join(pieces))}, {', '.join(args)})"


def _emit_service_traits(services: dict, types: dict | None = None) -> list[str]:
    types = types or {}
    out: list[str] = []
    for sname, service in services.items():
        _ident(sname, "service")
        out.append(f"pub trait {_svc(sname)}: Send + Sync {{")
        for mname, method in (service.get("methods") or {}).items():
            # The trait DECLARATION must carry the SAME `_mname` rename the impl
            # blocks, bridge proxy/dispatch, and every call site use (line ~3696,
            # ~8015, ~5478): a method named `drop`/`clone`/`as_ref`/… is renamed
            # so it does not collide with the `Drop` destructor or the smart
            # pointer the emitter wraps a service in, and the trait method the
            # impls satisfy has to spell the renamed name too or the impl fails
            # to name a trait member (and the user method is never dispatched).
            emitted_mname = _method_ident(mname)
            params = ", ".join(
                f"{_ident(p.get('name'), 'parameter')}: {_rust_type(p.get('type'), types)}"
                for p in method.get("params") or []
            )
            ret = _rust_type(method.get("returns"), types) if method.get("returns") else "()"
            if method.get("emission"):
                out.append("    /// emission: crosses the system boundary (DESIGN.md §3.5)")
            if method.get("idempotent"):
                out.append("    /// idempotent: safe to re-deliver — the runtime "
                           "may auto-retry a transient failure (item 44)")
            out.append(f"    fn {emitted_mname}(&self, {params}) -> {ret};")
        out.append("}")
        out.append("")
    return out


# ---------------------------------------------------------------------------
# issue #2009: the host-map write journal.
#
# The py reference tier's `assert no_residue` observes host-map STATE, not just
# the live-resource count: every key a BRACKETED effect wrote must be back where
# the first such write found it when the map is released, or an `undo` did not
# reverse its write. That fold is `backends/python/runtime.py`'s `_journal_note`
# (7400), `_not_reversed` (7412) and `_judge_journal` (7428); `_JOURNAL` (7397)
# is the bracket stack and `Frame._guard` (3690) re-arms it while an inverse
# runs. This module is the rust mirror of exactly those pieces.
#
# The journal is only ever READ by `assert no_residue`, and `src/revl/lower.py`
# lowers that statement to the bare IR step `{"step": "assert_no_residue"}` --
# it carries no data -- so the gate is document-level: a document whose
# lifecycle test asserts no residue gets the journal, and every other document
# emits byte-identically to before #2009, which is what keeps the self-host
# byte-agreement oracle green.
_JOURNAL_MODE = False


def _journal_readable(ir: dict) -> bool:
    """Whether some lifecycle test reads the journal (`assert no_residue`)."""
    return any(
        step.get("step") == "assert_no_residue"
        for test in (ir.get("tests") or [])
        if test.get("lifecycle")
        for step in (test.get("body") or []))


# The host Map verbs that WRITE. `insert`/`insert_if_absent` write a value,
# `remove` writes absence; `Map.new`, `drop`, `get`, `size` and `keys` do not.
_MAP_JOURNAL_VERBS = ("insert", "insert_if_absent", "remove")


def _node_writes_host_map(node) -> bool:
    """Whether a node is a host-Map write the journal must observe."""
    if not _JOURNAL_MODE or not isinstance(node, dict):
        return False
    if node.get("kind") != "call":
        return False
    return node.get("method") in _MAP_JOURNAL_VERBS


def _bracket_writes_host_map(step: dict) -> bool:
    """Whether an effect bracket acquires or undoes a host-Map write.

    Only such a bracket is armed/disarmed, so every other bracket emits the
    byte-identical pre-#2009 text. A write sitting in a `setup` step is NOT
    claimed here -- nothing arms around setup -- and stays unjournalled.
    """
    if not _JOURNAL_MODE:
        return False
    return any(_node_writes_host_map(step.get(key))
               for key in ("acquire", "expr", "undo"))


_MAP_JOURNAL_SLOTS = [
    ("impl<V> Map<V> {",
     "impl<V: Clone + PartialEq + std::fmt::Debug> Map<V> {"),
    ("""pub struct Map<V> {
    inner: std::sync::Arc<std::sync::Mutex<std::collections::HashMap<String, V>>>,
}""",
     """pub struct Map<V> {
    inner: std::sync::Arc<std::sync::Mutex<std::collections::HashMap<String, V>>>,
    journal: std::sync::Mutex<RevlMapJournal<V>>,
}"""),
    ("""        Self {
            inner: std::sync::Arc::new(std::sync::Mutex::new(std::collections::HashMap::new())),
        }""",
     """        Self {
            inner: std::sync::Arc::new(std::sync::Mutex::new(std::collections::HashMap::new())),
            journal: std::sync::Mutex::new(RevlMapJournal::default()),
        }"""),
    ("""    pub fn drop_(&self) {
        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));
        self.inner.lock().unwrap().clear();""",
     """    pub fn drop_(&self) {
        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));
        // py judges at `Map` release (`_judge_journal`, runtime.py:7428).
        self.journal_judge();
        self.inner.lock().unwrap().clear();"""),
    ("""    pub fn insert(&self, key: String, value: V) {
        self.inner.lock().unwrap().insert(key, value);""",
     """    pub fn insert(&self, key: String, value: V) {
        self.journal_note(&key, "insert");
        self.inner.lock().unwrap().insert(key, value);"""),
    ("""    pub fn insert_if_absent(&self, key: String, value: V) -> bool {
        use std::collections::hash_map::Entry;""",
     """    pub fn insert_if_absent(&self, key: String, value: V) -> bool {
        self.journal_note(&key, "insert_if_absent");
        use std::collections::hash_map::Entry;"""),
    ("""    pub fn remove(&self, key: &String) {
        self.inner.lock().unwrap().remove(key);""",
     """    pub fn remove(&self, key: &String) {
        self.journal_note(key, "remove");
        self.inner.lock().unwrap().remove(key);"""),
]


def _journal_runtime_lines() -> list[str]:
    """The rust mirror of py's `_JOURNAL` / `Map._journaled` machinery.

    `REVL_JOURNAL_DEPTH` is py's `_JOURNAL` stack reduced to the one fact the
    write verbs need -- "is a bracket open?" -- because the rust journal is
    owned by the Map rather than by the frame. `RevlMapJournal<V>` is py's
    `Map._journaled` (first-write-wins) plus `Map._reported`.
    """
    return [
        "// issue #2009: the host-map write journal. `assert no_residue`",
        "// observes host-map STATE, not just the live-resource count: every",
        "// key a bracketed effect wrote must be back where the first such",
        "// write found it when the map was released, or an `undo` did not",
        "// reverse its write. Mirrors backends/python/runtime.py's `_JOURNAL`",
        "// (7397), `_journal_note` (7400) and `_judge_journal` (7428).",
        "#[allow(dead_code)]",
        "struct RevlMapJournal<V> {",
        "    /// py `Map._journaled`: key -> (the value the key held before the",
        "    /// FIRST bracketed write of it, the verb that wrote it).",
        "    journaled: std::collections::HashMap<String, (Option<V>, String)>,",
        "    /// py `Map._reported`: a key already blamed is not blamed twice.",
        "    reported: std::collections::HashSet<String>,",
        "}",
        "",
        "impl<V> Default for RevlMapJournal<V> {",
        "    fn default() -> Self {",
        "        Self {",
        "            journaled: std::collections::HashMap::new(),",
        "            reported: std::collections::HashSet::new(),",
        "        }",
        "    }",
        "}",
        "",
        "thread_local! {",
        "    /// py `_JOURNAL`: non-zero while a bracket that writes the host Map",
        "    /// is open. A write made with no bracket open is not journalled --",
        "    /// only a bracketed write has an `undo` that must reverse it.",
        "    static REVL_JOURNAL_DEPTH: std::cell::Cell<i64> =",
        "        const { std::cell::Cell::new(0) };",
        "    /// The un-reversed writes found so far, read by `assert no_residue`.",
        "    /// Thread-local because `cargo test` runs tests on parallel threads.",
        "    static REVL_JOURNAL_MISSES: std::cell::RefCell<Vec<String>> =",
        "        const { std::cell::RefCell::new(Vec::new()) };",
        "}",
        "",
        "#[allow(dead_code)]",
        "fn revl_journal_arm() {",
        "    REVL_JOURNAL_DEPTH.with(|d| d.set(d.get() + 1));",
        "}",
        "",
        "#[allow(dead_code)]",
        "fn revl_journal_disarm() {",
        "    REVL_JOURNAL_DEPTH.with(|d| d.set(d.get() - 1));",
        "}",
        "",
        "#[allow(dead_code)]",
        "fn revl_journal_reset() {",
        "    REVL_JOURNAL_DEPTH.with(|d| d.set(0));",
        "    REVL_JOURNAL_MISSES.with(|m| m.borrow_mut().clear());",
        "}",
        "",
        "#[allow(dead_code)]",
        "fn revl_journal_misses() -> Vec<String> {",
        "    REVL_JOURNAL_MISSES.with(|m| m.borrow().clone())",
        "}",
        "",
        "/// py `_shown` (7440): `absent`, else the value's debug form.",
        "#[allow(dead_code)]",
        "fn revl_journal_shown<V: std::fmt::Debug>(value: &Option<V>) -> String {",
        "    match value {",
        "        None => \"absent\".to_string(),",
        "        Some(v) => format!(\"{:?}\", v),",
        "    }",
        "}",
        "",
        "/// py `_same_value` (7445): presence compared when either side is absent,",
        "/// else equality. This is the bound the journal needs, and the reason a",
        "/// journal-mode `Map<V>` requires `PartialEq` (see the PR gap list).",
        "#[allow(dead_code)]",
        "fn revl_journal_same<V: PartialEq>(a: &Option<V>, b: &Option<V>) -> bool {",
        "    match (a, b) {",
        "        (None, None) => true,",
        "        (Some(x), Some(y)) => x == y,",
        "        _ => false,",
        "    }",
        "}",
        "",
        "/// py `_not_reversed`'s `NotReversed` message (runtime.py:7412-7427).",
        "#[allow(dead_code)]",
        "fn revl_journal_message<V: std::fmt::Debug>(",
        "    key: &str,",
        "    prior: &Option<V>,",
        "    verb: &str,",
        "    now: &Option<V>,",
        ") -> String {",
        "    format!(",
        "        \"map key {:?} held {} before the first bracketed `{}` of it and \\",
        "{} when the map was released: an undo did not reverse its write\",",
        "        key,",
        "        revl_journal_shown(prior),",
        "        verb,",
        "        revl_journal_shown(now),",
        "    )",
        "}",
        "",
    ]

def _journal_impl_lines() -> list[str]:
    """The journal methods, appended after the base `Map<V>` impls.

    `journal_note` mirrors py `_journal_note` (7400): first write wins, so the
    undo's own `remove` cannot overwrite the recorded prior. `journal_judge`
    mirrors py `_judge_journal` (7428) and is called from `drop_` -- py judges
    at `Map` release too.
    """
    return [
        "impl<V: Clone + PartialEq + std::fmt::Debug> Map<V> {",
        "    /// py `_journal_note` (runtime.py:7400): while a bracket is open,",
        "    /// remember the value the key held BEFORE the first bracketed write",
        "    /// of it, and the verb that wrote it.",
        "    #[allow(dead_code)]",
        "    fn journal_note(&self, key: &String, verb: &str) {",
        "        if REVL_JOURNAL_DEPTH.with(|d| d.get()) <= 0 {",
        "            return;",
        "        }",
        "        let prior = self.inner.lock().unwrap().get(key).cloned();",
        "        let mut j = self.journal.lock().unwrap();",
        "        if !j.journaled.contains_key(key) {",
        "            j.journaled.insert(key.clone(), (prior, verb.to_string()));",
        "        }",
        "    }",
        "    /// py `_judge_journal` (runtime.py:7428): every journalled key that is",
        "    /// not where the first bracketed write found it is an un-reversed",
        "    /// write -- py's `_not_reversed` (runtime.py:7412).",
        "    #[allow(dead_code)]",
        "    fn journal_judge(&self) {",
        "        let taken: Vec<(String, Option<V>, String)> = {",
        "            let mut j = self.journal.lock().unwrap();",
        "            j.journaled.drain().map(|(k, (v, w))| (k, v, w)).collect()",
        "        };",
        "        for (key, prior, verb) in taken {",
        "            if self.journal.lock().unwrap().reported.contains(&key) {",
        "                continue;",
        "            }",
        "            let now = self.inner.lock().unwrap().get(&key).cloned();",
        "            if revl_journal_same(&prior, &now) {",
        "                continue;",
        "            }",
        "            self.journal.lock().unwrap().reported.insert(key.clone());",
        "            let msg = revl_journal_message(&key, &prior, &verb, &now);",
        "            REVL_JOURNAL_MISSES.with(|m| m.borrow_mut().push(msg));",
        "        }",
        "    }",
        "}",
        "",
    ]

def _emit_host_stubs(ir: dict) -> list[str]:
    """Emit the minimal revl host runtime for objects used by this document.

    The objects are intentionally small and dependency-free (std only): ``Map``
    is a real ``String -> String`` map, ``Pool`` is a real bounded connection
    pool over a deterministic in-memory database, and ``Job`` is a real
    cancellable future so component ``await`` steps have genuine async state to
    await.  None of them panic with ``todo!()``.

    Pool/Job semantics are normative and shared across tiers — see
    ``backends/python/runtime.py``, section ``.. _pool-job-semantics:``.  This
    tier reports misuse (exhaustion, use-after-close, awaiting a cancelled
    job) by panicking, because the emitted call sites are infallible.
    """
    used: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "host":
                used.add((node.get("fn") or "").split(".")[0])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("components"))
    walk(ir.get("functions"))
    walk(ir.get("tests"))
    walk(ir.get("types"))

    out: list[str] = []
    lifecycle_present = any(t.get("lifecycle") for t in (ir.get("tests") or []))
    # A timer takes a live-resource slot on arming (its schedule ↔ cancel joins
    # the same R1 acquire/release accounting), so it needs the counter too.
    timer_present = _uses_timer(ir.get("components") or [])
    # item 130: a stream provider/subscription is a live host resource too — it
    # takes a slot on acquisition and returns it in `close`, so a listener that
    # outlives its owner surfaces as residue.
    if ("Map" in used or "Pool" in used or "Stream" in used
            or lifecycle_present or timer_present):
        # R1 live-resource accounting (docs/backend-ir.md §Required semantics,
        # the same pairing the py reference tier's `assert no_residue` checks):
        # every host object acquired must be released by its `undo`, or the
        # lifecycle `assert no_residue` fails. The counter is process-wide, so
        # it is per-test and cross-test safe: a clean test returns to zero.
        # Thread-local: `cargo test` runs each #[test] on its own thread, and
        # a process-wide counter would race across tests running in parallel.
        out.extend([
            "/// R1 live-resource counter (lifecycle `assert no_residue`).",
            "/// Thread-local because `cargo test` runs tests on parallel",
            "/// threads: each test must observe only its own acquisitions.",
            "thread_local! {",
            "    static REVL_LIVE_HOST_RESOURCES: std::cell::Cell<i64> = const {",
            "        std::cell::Cell::new(0)",
            "    };",
            "}",
            "",
        ])
    if _JOURNAL_MODE:
        # The journal block must precede `Map<V>`: the struct holds one. It is
        # emitted whenever a lifecycle test reads the journal, not only when
        # this document happens to use a Map: `revl_journal_reset` and
        # `revl_journal_misses` are called from `assert no_residue` either
        # way, and a document whose components hold no map still has to link.
        out.extend(_journal_runtime_lines())
    if "Map" in used:
        out.extend(
            [
                # FR-4 (docs/v2.0-roadmap.md item 77(c)): the host Map is
                # generic over its value type, `V` inferred per site from how
                # the map is used (the session ledger is `Map[Str, List[Msg]]`).
                # Every revl value type derives Clone on this tier, so the
                # `get` copy (via `.cloned()`) is total.
                "/// revl host object: a small thread-safe map with String keys.",
                "/// The value type is generic — each site's `Map.new()` pins `V`",
                "/// (FR-4: `Map[Str, List[Msg]]` and friends, not just String).",
                "pub struct Map<V> {",
                "    inner: std::sync::Arc<std::sync::Mutex<std::collections::HashMap<String, V>>>,",
                "}",
                "impl<V> Map<V> {",
                "    pub fn new() -> Self {",
                "        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() + 1));",
                "        Self {",
                "            inner: std::sync::Arc::new(std::sync::Mutex::new(std::collections::HashMap::new())),",
                "        }",
                "    }",
                "    pub fn drop_(&self) {",
                "        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));",
                "        self.inner.lock().unwrap().clear();",
                "    }",
                "    pub fn insert(&self, key: String, value: V) {",
                "        self.inner.lock().unwrap().insert(key, value);",
                "    }",
                "    // The atomic compare-and-set (item 397). ONE `lock()` spans the",
                "    // membership test AND the insert via the entry API, so no thread",
                "    // can witness the probe and the write as separable steps. Returns",
                "    // whether it inserted; a `false` (key present) leaves the existing",
                "    // value untouched. Under N concurrent callers, exactly one `true`.",
                "    pub fn insert_if_absent(&self, key: String, value: V) -> bool {",
                "        use std::collections::hash_map::Entry;",
                "        match self.inner.lock().unwrap().entry(key) {",
                "            Entry::Occupied(_) => false,",
                "            Entry::Vacant(e) => { e.insert(value); true }",
                "        }",
                "    }",
                "    pub fn remove(&self, key: &String) {",
                "        self.inner.lock().unwrap().remove(key);",
                "    }",
                "    // Iteration surface (docs/stdlib-2.0.md §Map): the checker",
                "    // promises `size()`/`keys()` on a host `Map.new()` receiver, and",
                "    // emit lowers both as method calls on this object. `size` is the",
                "    // entry count; `keys` yields the keys in ascending canonical Str",
                "    // order — Rust's `String: Ord` is byte-wise over UTF-8, which is",
                "    // exactly code-point order, so a plain sort is canonical. Both are",
                "    // read-only queries, no host trace.",
                "    pub fn size(&self) -> i64 {",
                "        self.inner.lock().unwrap().len() as i64",
                "    }",
                "    pub fn keys(&self) -> Vec<String> {",
                "        let mut ks: Vec<String> =",
                "            self.inner.lock().unwrap().keys().cloned().collect();",
                "        ks.sort();",
                "        ks",
                "    }",
                "}",
                "impl<V: Clone> Map<V> {",
                "    // The key is borrowed, not moved: a component that reads then",
                "    // writes the same key (the session ledger) keeps owning it.",
                "    pub fn get(&self, key: &String) -> Option<V> {",
                "        self.inner.lock().unwrap().get(key).cloned()",
                "    }",
                "}",
                "",
            ]
        )
    if "Pool" in used:
        out.extend(
            [
                "/// revl host object: a bounded connection pool over a deterministic",
                "/// in-memory database (no driver dependency).  Semantics are shared",
                "/// across tiers — backends/python/runtime.py, `.. _pool-job-semantics:`:",
                "/// `size` connections numbered 1..size, acquire/release accounting,",
                "/// statements borrow a connection for their duration, `close` releases",
                "/// everything, and exhaustion / use-after-close panic.",
                "pub struct Pool {",
                "    url: String,",
                "    size: i64,",
                "    state: std::sync::Mutex<PoolState>,",
                "}",
                "struct PoolState {",
                "    idle: Vec<i64>,",
                "    in_use: Vec<i64>,",
                "    closed: bool,",
                "}",
                "impl Pool {",
                "    pub fn open(url: String, size: i64) -> Self {",
                "        if size < 1 {",
                "            panic!(\"pool size must be an integer >= 1 (got {})\", size);",
                "        }",
                "        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() + 1));",
                "        Self {",
                "            url,",
                "            size,",
                "            state: std::sync::Mutex::new(PoolState {",
                "                idle: (1..=size).collect(),",
                "                in_use: Vec::new(),",
                "                closed: false,",
                "            }),",
                "        }",
                "    }",
                "    pub fn url(&self) -> String {",
                "        self.url.clone()",
                "    }",
                "    pub fn capacity(&self) -> i64 {",
                "        if self.state.lock().unwrap().closed { 0i64 } else { self.size }",
                "    }",
                "    pub fn in_use(&self) -> i64 {",
                "        self.state.lock().unwrap().in_use.len() as i64",
                "    }",
                "    pub fn available(&self) -> i64 {",
                "        self.state.lock().unwrap().idle.len() as i64",
                "    }",
                "    // NB: never panic while the guard is held — a panic under the",
                "    // lock poisons the Mutex, and every later call would then fail",
                "    // with a PoisonError instead of the intended message (which is",
                "    // not what the other tiers do: there the pool stays usable).",
                "    fn borrow_conn(&self, op: &str) -> i64 {",
                "        let outcome = {",
                "            let mut state = self.state.lock().unwrap();",
                "            if state.closed {",
                "                Err(format!(\"pool.{} after close/drop — use-after-free\", op))",
                "            } else if state.idle.is_empty() {",
                "                Err(format!(",
                "                    \"pool.{} exhausted (size={}, in_use={})\",",
                "                    op,",
                "                    self.size,",
                "                    state.in_use.len()",
                "                ))",
                "            } else {",
                "                let conn = state.idle.remove(0);",
                "                state.in_use.push(conn);",
                "                Ok(conn)",
                "            }",
                "        };",
                "        match outcome {",
                "            Ok(conn) => conn,",
                "            Err(message) => panic!(\"{}\", message),",
                "        }",
                "    }",
                "    fn give_back(&self, conn: i64) {",
                "        let mut state = self.state.lock().unwrap();",
                "        if let Some(pos) = state.in_use.iter().position(|c| *c == conn) {",
                "            state.in_use.remove(pos);",
                "        }",
                "        state.idle.push(conn);",
                "        state.idle.sort_unstable();",
                "    }",
                "    pub fn acquire(&self) -> i64 {",
                "        self.borrow_conn(\"acquire\")",
                "    }",
                "    pub fn release(&self, conn: i64) {",
                "        let outcome = {",
                "            let state = self.state.lock().unwrap();",
                "            if state.closed {",
                "                Err(String::from(\"pool.release after close/drop — use-after-free\"))",
                "            } else if !state.in_use.contains(&conn) {",
                "                Err(format!(\"pool.release conn={} is not checked out\", conn))",
                "            } else {",
                "                Ok(())",
                "            }",
                "        };",
                "        if let Err(message) = outcome {",
                "            panic!(\"{}\", message);",
                "        }",
                "        self.give_back(conn);",
                "    }",
                "    pub fn close(&self) {",
                "        let already_closed = {",
                "            let mut state = self.state.lock().unwrap();",
                "            if state.closed {",
                "                true",
                "            } else {",
                "                state.in_use.clear();",
                "                state.idle.clear();",
                "                state.closed = true;",
                "                false",
                "            }",
                "        };",
                "        if already_closed {",
                "            panic!(\"pool.close after close/drop — use-after-free\");",
                "        }",
                "        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));",
                "    }",
                "    pub fn query(&self, _sql: String) -> Vec<Value> {",
                "        let conn = self.borrow_conn(\"query\");",
                "        self.give_back(conn);",
                "        Vec::new()",
                "    }",
                "    pub fn execute(&self, _sql: String) -> i64 {",
                "        let conn = self.borrow_conn(\"execute\");",
                "        self.give_back(conn);",
                "        1i64",
                "    }",
                "}",
                "",
            ]
        )
    if "Job" in used:
        out.extend(
            [
                "/// revl host object: a cancellable asynchronous unit of work.",
                "/// Semantics are shared across tiers — backends/python/runtime.py,",
                "/// `.. _pool-job-semantics:`: a job completes after exactly",
                "/// `Job::TICKS` scheduler turns (no timer, so tests stay deterministic),",
                "/// carries a cancellation token, and panics if awaited after",
                "/// cancellation.  `Job::spawn` hands back the handle (the tier-neutral",
                "/// `Job.run` of the other backends); `Job::run` is the async shorthand",
                "/// the emitted `await Job.run(name)` call site uses.",
                "pub struct Job;",
                "/// 0 = pending, 1 = done, 2 = cancelled",
                "#[derive(Clone)]",
                "pub struct JobToken(std::sync::Arc<std::sync::atomic::AtomicU8>);",
                "impl JobToken {",
                "    /// pending -> cancelled (true); a no-op returning false otherwise.",
                "    pub fn cancel(&self) -> bool {",
                "        self.0",
                "            .compare_exchange(",
                "                0u8,",
                "                2u8,",
                "                std::sync::atomic::Ordering::SeqCst,",
                "                std::sync::atomic::Ordering::SeqCst,",
                "            )",
                "            .is_ok()",
                "    }",
                "    pub fn state(&self) -> &'static str {",
                "        match self.0.load(std::sync::atomic::Ordering::SeqCst) {",
                "            1u8 => \"done\",",
                "            2u8 => \"cancelled\",",
                "            _ => \"pending\",",
                "        }",
                "    }",
                "}",
                "pub struct JobHandle {",
                "    name: String,",
                "    remaining: u32,",
                "    state: std::sync::Arc<std::sync::atomic::AtomicU8>,",
                "}",
                "impl JobHandle {",
                "    pub fn name(&self) -> String {",
                "        self.name.clone()",
                "    }",
                "    pub fn token(&self) -> JobToken {",
                "        JobToken(self.state.clone())",
                "    }",
                "    pub fn state(&self) -> &'static str {",
                "        self.token().state()",
                "    }",
                "    pub fn cancel(&self) -> bool {",
                "        self.token().cancel()",
                "    }",
                "}",
                "impl std::future::Future for JobHandle {",
                "    type Output = String;",
                "    fn poll(",
                "        self: std::pin::Pin<&mut Self>,",
                "        cx: &mut std::task::Context<'_>,",
                "    ) -> std::task::Poll<String> {",
                "        let this = self.get_mut();",
                "        match this.state.load(std::sync::atomic::Ordering::SeqCst) {",
                "            1u8 => return std::task::Poll::Ready(this.name.clone()),",
                "            2u8 => panic!(\"job \\\"{}\\\" cancelled\", this.name),",
                "            _ => {}",
                "        }",
                "        if this.remaining == 0u32 {",
                "            this.state",
                "                .store(1u8, std::sync::atomic::Ordering::SeqCst);",
                "            return std::task::Poll::Ready(this.name.clone());",
                "        }",
                "        this.remaining -= 1u32;",
                "        cx.waker().wake_by_ref();",
                "        std::task::Poll::Pending",
                "    }",
                "}",
                "impl Job {",
                "    /// scheduler turns of simulated work (same number on every tier)",
                "    pub const TICKS: u32 = 5u32;",
                "    /// Schedule a cancellable job.  The handle is the future; take",
                "    /// `handle.token()` first if you need to cancel it from elsewhere.",
                "    pub fn spawn(name: String) -> JobHandle {",
                "        JobHandle {",
                "            name,",
                "            remaining: Self::TICKS,",
                "            state: std::sync::Arc::new(std::sync::atomic::AtomicU8::new(0u8)),",
                "        }",
                "    }",
                "    /// Run a job to completion — the `await Job.run(name)` form emitted",
                "    /// code uses.  On this path a divert cancels by dropping the future;",
                "    /// use `spawn` when the host needs an explicit cancellation token.",
                "    pub async fn run(name: String) -> String {",
                "        Self::spawn(name).await",
                "    }",
                "}",
                "",
            ]
        )
    # item 130 Slice 5: a document holding an `on <Event> as … in <sub>` handler
    # needs the typed-event contract (schema + bounded dedup window) even when
    # the subscription's provider is not a `Stream.source()` host node (it can
    # arrive as a required service), and the contract traces through
    # `revl_stream_record`, so the stream host runtime comes with it.
    stream_event = _uses_stream_event(ir)
    if "Stream" in used or stream_event:
        out.extend(_stream_host_rust())
        # Gated so a plain `every … in` program's emitted crate stays
        # byte-identical.
        if stream_event:
            out.extend(_stream_event_host_rust())
    if _JOURNAL_MODE and "Map" in used:
        # issue #2009: rewrite the host Map text in place. A slot that no
        # longer matches means the Map runtime moved under the journal, so
        # fail loudly rather than emit an unjournalled map.
        text = "\n".join(out)
        for old, new in _MAP_JOURNAL_SLOTS:
            hits = text.count(old)
            if hits != 1:
                raise EmitError(
                    "issue #2009: the host Map runtime moved -- the "
                    "journal slot %r matched %d times" % (old[:60], hits))
            text = text.replace(old, new)
        out = text.split("\n")
        out.extend(_journal_impl_lines())
    return out


def _stream_host_rust() -> list[str]:
    """The stream host runtime. In `_SECRET_MODE`, `revl_stream_record` — the ONE
    choke point every stream host trace mark passes through, and the one that
    interpolates a free-form `emit`ted item (`stream.emit {item}`) — first reads
    the mark through the registry, so a held `Secret[T]` an item quotes never
    reaches `revl_stream_marks()`. Byte-identical to before outside secret mode
    (the golden oracle and the selfhost mirror both run with it off)."""
    if not _SECRET_MODE:
        return _STREAM_HOST_RUST
    out: list[str] = []
    for line in _STREAM_HOST_RUST:
        out.append(line)
        if line == "fn revl_stream_record(mark: String) {":
            out.append("    let mark = revl_redact_text(mark);")
    return out


# item 130 Slice 3 — `Stream[T]` on cordis-rs (a BLOCKING tier).
#
# docs/design/130-stream-reactive-types.md §4.6, the rust row: this tier erases
# the async color; `next` blocks on a race between the item queue and the
# subscription's CANCEL signal, and `close` trips that signal. The design names
# `crossbeam`'s `select!`; the emitted crate carries only cordis and serde, so
# the same race is spelled with the std primitive that expresses it — a `Mutex`
# + `Condvar` park whose wake conditions are exactly item / terminal / cancel,
# with the cancel checked FIRST. The guarantee is identical and the dependency
# set is unchanged; the priority has to be explicit either way, since neither a
# `select!` nor a condvar wake orders ready cases on its own.
#
# The two properties this block is accountable for:
#   * §9 Part A — `close` trips the cancel flag and notifies, synchronously,
#     without waiting for the parked `next`. So the bracket inverse is reachable
#     off the teardown thread and teardown never deadlocks behind a park.
#   * §9 Part B — a provider `close`/`fault` delivers `Closed`/`Faulted` to every
#     live subscription; `merge` counts its upstreams so the LAST source's close
#     still terminates a consumer parked on the fan-in.
_STREAM_HOST_RUST = r'''
/// revl host object: the `Stream[T]` provider/consumer pair (item 130).
/// The blocking-tier lowering — `next` parks on a race between the item queue
/// and the cancel signal; `close` trips the cancel signal. Unloading the
/// subscription owner runs `close` (the bracket inverse), which resolves a
/// parked `next` as the `Closed` terminal: the core guarantee, delivered by the
/// same LIFO teardown any bracket rides.
#[derive(Debug, PartialEq)]
pub enum StreamNext {
    /// one item
    Item(String),
    /// the `Closed` terminal — an orderly provider close, or the owner's own
    /// `close` tripping the cancel signal
    Closed,
}

/// The bounded buffer every subscription gets: there are no unbounded buffers
/// (design §4.4). Overflow under the default `error` policy is a
/// `Faulted(overflow)` terminal — deterministic, never a silent drop.
pub const STREAM_BUFFER_CAPACITY: usize = 8;

static REVL_STREAM_IDS: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(1);

fn revl_stream_next_id() -> u64 {
    REVL_STREAM_IDS.fetch_add(1, std::sync::atomic::Ordering::SeqCst)
}

#[derive(Default)]
struct StreamState {
    subs: Vec<std::sync::Arc<SubscriptionInner>>,
    down: Vec<std::sync::Arc<StreamInner>>,
    up: Vec<std::sync::Arc<StreamInner>>,
    /// upstream sources not yet terminal (a derived stream only)
    pending: usize,
    /// 0 open, 1 closed, 2 faulted
    state: u8,
    reason: String,
    released: bool,
    /// items a `take(n)` link still forwards
    remaining: usize,
}

/// One link of a derived-stream combinator chain (item 130 Slice 2, §1). The
/// transforms are G6-pure (rule 3.5), enforced at admission, so a link never
/// introduces an effect, a suspension or a failure path of its own.
enum StreamStage {
    Map(Box<dyn Fn(String) -> String + Send + Sync>),
    Filter(Box<dyn Fn(String) -> bool + Send + Sync>),
    Take,
}

struct StreamInner {
    id: u64,
    kind: &'static str,
    /// the combinator this link applies, when it is one
    stage: Option<StreamStage>,
    st: std::sync::Mutex<StreamState>,
}

/// The PROVIDER side: a source (`Stream.source()`) or the derived stream behind
/// `subscribe merge(a, b)`. Both are the same object, so a merged stream is
/// itself a terminal-delivering provider another `merge` can take.
#[derive(Clone)]
pub struct Stream {
    inner: std::sync::Arc<StreamInner>,
}

#[derive(Default)]
struct StreamRegistry {
    streams: Vec<std::sync::Arc<StreamInner>>,
    subs: Vec<std::sync::Arc<SubscriptionInner>>,
    /// ordered trace of stream host operations, so a scenario can assert the
    /// exact acquire/inverse ORDER (the LIFO teardown the core guarantee is)
    marks: Vec<String>,
}

/// Process-wide registry of providers and subscriptions, so a scenario can
/// drive a provider from another thread and assert residue (the rust mirror of
/// the py reference's `Stream.sources()` / `Stream.pending()`).
static REVL_STREAM_REGISTRY: std::sync::OnceLock<std::sync::Mutex<StreamRegistry>> =
    std::sync::OnceLock::new();

fn revl_stream_registry<R>(f: impl FnOnce(&mut StreamRegistry) -> R) -> R {
    let cell = REVL_STREAM_REGISTRY
        .get_or_init(|| std::sync::Mutex::new(StreamRegistry::default()));
    let mut guard = cell.lock().unwrap_or_else(|e| e.into_inner());
    f(&mut guard)
}

fn revl_stream_record(mark: String) {
    revl_stream_registry(|r| r.marks.push(mark));
}

/// The ordered stream host trace (acquire/inverse marks), so a scenario can
/// assert LIFO teardown — the go tier's `HostMarks` under another name.
pub fn revl_stream_marks() -> Vec<String> {
    revl_stream_registry(|r| r.marks.clone())
}

impl Stream {
    fn make(kind: &'static str, up: Vec<std::sync::Arc<StreamInner>>) -> Self {
        Self::make_stage(kind, up, None, 0usize, format!("stream.{} open", kind))
    }

    fn make_stage(
        kind: &'static str,
        up: Vec<std::sync::Arc<StreamInner>>,
        stage: Option<StreamStage>,
        remaining: usize,
        mark: String,
    ) -> Self {
        let pending = up.len();
        let inner = std::sync::Arc::new(StreamInner {
            id: revl_stream_next_id(),
            kind,
            stage,
            st: std::sync::Mutex::new(StreamState {
                up,
                pending,
                remaining,
                ..Default::default()
            }),
        });
        revl_stream_registry(|r| r.streams.push(inner.clone()));
        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() + 1));
        revl_stream_record(mark);
        Stream { inner }
    }

    /// One link of a derived-stream combinator chain — `map(f)`, `filter(p)` or
    /// `take(n)` (design §1, Slice 2). A link is BOTH a subscriber of its
    /// upstream and an upstream of the next link, so a chain is
    /// `Stream -> stage -> … -> Subscription` and neither the provider nor the
    /// subscription needs to know the chain is there.
    ///
    /// A link is DERIVED — owned by the subscription below it, never a bracket
    /// of its own — so `close` unwinds the whole chain down to (but not
    /// including) the provider, which is left to its OWN bracket. Teardown
    /// stays one LIFO stack.
    fn link(up: &Stream, name: &'static str, stage: Option<StreamStage>,
            remaining: usize) -> Self {
        let s = Self::make_stage(
            "stage", vec![up.inner.clone()], stage, remaining,
            format!("stream.stage {}", name));
        up.inner.attach_down(&s.inner);
        s
    }

    /// `map(f)`: every item is transformed by a pure arrow.
    pub fn map(up: &Stream, f: impl Fn(String) -> String + Send + Sync + 'static) -> Self {
        Self::link(up, "map", Some(StreamStage::Map(Box::new(f))), 0usize)
    }

    /// `filter(p)`: an item the predicate rejects is not forwarded. A rejection
    /// is NOT backpressure — the provider's emit succeeded, this derived stream
    /// simply has nothing to carry — so the link still reports acceptance.
    pub fn filter(up: &Stream, p: impl Fn(String) -> bool + Send + Sync + 'static) -> Self {
        Self::link(up, "filter", Some(StreamStage::Filter(Box::new(p))), 0usize)
    }

    /// `take(n)`: the derived stream ends with a `Closed` TERMINAL after n
    /// ACCEPTED items (never silence, §4.3) and detaches from its upstream so
    /// the provider stops feeding it.
    pub fn take(up: &Stream, n: usize) -> Self {
        Self::link(up, "take", Some(StreamStage::Take), n)
    }

    /// Open a provider.
    pub fn source() -> Self {
        Self::make("source", Vec::new())
    }

    /// The fan-in behind `subscribe merge(a, b)` — one derived stream from two
    /// (design §1). NOT a bracket of its own: the merged stream is DERIVED,
    /// owned by the subscription opened on it, so multi-source teardown rides
    /// the ONE bracket the `subscribe` registers. The subscription's `close`
    /// closes the merge; closing the merge detaches it from both upstreams;
    /// each source is left to its own bracket. One LIFO stack, and no source
    /// keeps feeding — or holding a reference to — a fan-in whose owner is gone.
    pub fn merge(a: &Stream, b: &Stream) -> Self {
        let m = Self::make("merge", vec![a.inner.clone(), b.inner.clone()]);
        a.inner.attach_down(&m.inner);
        b.inner.attach_down(&m.inner);
        m
    }

    /// Open the single-consumer subscription a `subscribe` bracket binds.
    /// `capacity` is the declared `buffer` (0 = the default); every buffer is
    /// BOUNDED either way, since there are no unbounded buffers (design §4.4).
    pub fn subscribe(src: &Stream, policy: &str, capacity: usize) -> Subscription {
        Subscription::open(src.inner.clone(), policy, capacity)
    }

    /// Deliver one item to the single consumer (and into any merged stream fed
    /// by this provider). A no-op once terminal.
    ///
    /// The return is downstream ACCEPTANCE, not merely "the provider was open":
    /// a `block` pause or an `error` overflow below reaches the provider through
    /// this value rather than being swallowed, which is what makes `block`
    /// backpressure (§4.4) observable at all. The trace says which it was, so a
    /// refusal is never silent, and the line matches the py reference and ts
    /// tiers byte for byte.
    pub fn emit(&self, item: String) -> bool {
        if self.inner.st.lock().unwrap().state != 0u8 {
            return false;
        }
        let accepted = self.inner.forward(&item);
        if accepted {
            revl_stream_record(format!("stream.emit {}", item));
        } else {
            revl_stream_record(format!("stream.emit {} refused", item));
        }
        accepted
    }

    /// The provider's terminal-delivering inverse (§9 Part B) and, for a merged
    /// stream, its detach from both upstreams. Idempotent; the live-resource
    /// slot is released exactly once, so a provider that FAULTED and is then
    /// unloaded still leaves no residue.
    pub fn close(&self) -> bool {
        self.inner.close()
    }

    /// A provider abort: every outstanding `next` resolves to `Faulted`, never a
    /// silent pending (design §4.3).
    pub fn fault(&self, reason: String) -> bool {
        self.inner.fault(&reason)
    }

    pub fn kind(&self) -> &'static str {
        self.inner.kind
    }
}

impl StreamInner {
    fn attach_down(&self, m: &std::sync::Arc<StreamInner>) {
        let terminal = {
            let mut st = self.st.lock().unwrap();
            if st.state == 0u8 {
                st.down.push(m.clone());
                None
            } else {
                Some((st.state, st.reason.clone()))
            }
        };
        if let Some((state, reason)) = terminal {
            m.upstream_terminal(state, &reason);
        }
    }

    fn detach_down(&self, id: u64) {
        let mut st = self.st.lock().unwrap();
        st.down.retain(|d| d.id != id);
    }

    fn detach_sub(&self, id: u64) {
        let mut st = self.st.lock().unwrap();
        st.subs.retain(|s| s.id != id);
    }

    /// Carry one item to this stream's consumer and into any derived stream fed
    /// by it, applying this link's combinator first when it is one.
    ///
    /// Answers downstream ACCEPTANCE, exactly as the py reference does: an
    /// `error` overflow anywhere below reaches the provider through the chain
    /// rather than being swallowed by a link, which is also what `take(n)`
    /// counts — an item the consumer never accepted does not spend the budget.
    fn forward(&self, item: &str) -> bool {
        // `take(n)` RESERVES its slot under the lock and refunds it if the
        // delivery is refused, rather than reading the budget here and
        // decrementing it after the forward. Two concurrent emits could
        // otherwise both observe `remaining == 1` and deliver n+1 items — a
        // divergence from the py reference (single-threaded, so it cannot have
        // the race) that would only show under load.
        let (subs, downs, ups, reserved, last) = {
            let mut st = self.st.lock().unwrap();
            if st.state != 0u8 {
                return false;
            }
            let mut reserved = false;
            let mut last = false;
            if matches!(self.stage, Some(StreamStage::Take)) {
                if st.remaining == 0 {
                    return false;
                }
                st.remaining -= 1;
                reserved = true;
                last = st.remaining == 0;
            }
            (st.subs.clone(), st.down.clone(), st.up.clone(), reserved, last)
        };
        let carried;
        let item = match &self.stage {
            Some(StreamStage::Map(f)) => {
                carried = f(item.to_string());
                carried.as_str()
            }
            Some(StreamStage::Filter(p)) => {
                if !p(item.to_string()) {
                    // a predicate rejection is not backpressure: the provider's
                    // emit succeeded, this derived stream simply has nothing to
                    // forward.
                    return true;
                }
                item
            }
            _ => item,
        };
        let mut accepted = true;
        for sub in subs.iter() {
            if !sub.deliver(item) {
                accepted = false;
            }
        }
        for d in downs.iter() {
            if !d.forward(item) {
                accepted = false;
            }
        }
        if reserved {
            if !accepted {
                // refused downstream: the item never landed, so it does not
                // spend the budget (the py reference decrements only on
                // acceptance).
                let mut st = self.st.lock().unwrap();
                st.remaining += 1;
            } else if last {
                // `take(n)` is exhausted: the derived stream ends with a
                // `Closed` TERMINAL pushed downstream (never silence, §4.3) and
                // detaches from its upstream so the provider stops feeding it.
                // The link itself stays live until the subscription's bracket
                // inverse closes it, so the chain still unwinds as one LIFO
                // stack.
                revl_stream_record(String::from("stream.take exhausted"));
                for u in ups.iter() {
                    u.detach_down(self.id);
                }
                for sub in subs.iter() {
                    sub.terminate(1u8, "");
                }
                for d in downs.iter() {
                    d.upstream_terminal(1u8, "");
                }
            }
        }
        accepted
    }

    fn close(&self) -> bool {
        let (first, release, subs, downs, ups) = {
            let mut st = self.st.lock().unwrap();
            let first = st.state == 0u8;
            if first {
                st.state = 1u8;
            }
            let release = !st.released;
            st.released = true;
            let ups = std::mem::take(&mut st.up);
            (first, release, st.subs.clone(), st.down.clone(), ups)
        };
        if first {
            for sub in subs {
                sub.terminate(1u8, "");
            }
            for d in downs {
                d.upstream_terminal(1u8, "");
            }
        }
        // A merged stream leaves its upstreams on the way out. A DERIVED
        // upstream (a nested `merge`) is owned by this one, so it closes with
        // it; a plain source is left to its own bracket.
        for u in ups {
            u.detach_down(self.id);
            if u.kind != "source" {
                u.close();
            }
        }
        if release {
            REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));
            revl_stream_record(match &self.stage {
                Some(StreamStage::Map(_)) => String::from("stream.stage close map"),
                Some(StreamStage::Filter(_)) => String::from("stream.stage close filter"),
                Some(StreamStage::Take) => String::from("stream.stage close take"),
                None => format!("stream.{} close", self.kind),
            });
        }
        first
    }

    fn fault(&self, reason: &str) -> bool {
        let (subs, downs) = {
            let mut st = self.st.lock().unwrap();
            if st.state != 0u8 {
                return false;
            }
            st.state = 2u8;
            st.reason = reason.to_string();
            (st.subs.clone(), st.down.clone())
        };
        revl_stream_record(format!("stream.{} fault {}", self.kind, reason));
        for sub in subs {
            sub.terminate(2u8, reason);
        }
        for d in downs {
            d.upstream_terminal(2u8, reason);
        }
        true
    }

    /// How a merged stream learns one of its sources is done. A FAULT
    /// propagates at once — no silent loss. An orderly CLOSE only counts down:
    /// the fan-in stays live while any source is, so one source's death never
    /// strands a consumer the other can still feed, and when the LAST source
    /// closes the merged stream delivers its own `Closed` — a parked `next` is
    /// terminated, never left waiting on a dead fan-in.
    fn upstream_terminal(&self, state: u8, reason: &str) {
        let out = {
            let mut st = self.st.lock().unwrap();
            if st.state != 0u8 {
                None
            } else if state == 2u8 {
                st.state = 2u8;
                st.reason = reason.to_string();
                Some((2u8, st.subs.clone(), st.down.clone()))
            } else {
                st.pending = st.pending.saturating_sub(1);
                if st.pending > 0 {
                    None
                } else {
                    st.state = 1u8;
                    Some((1u8, st.subs.clone(), st.down.clone()))
                }
            }
        };
        if let Some((kind, subs, downs)) = out {
            for sub in subs {
                sub.terminate(kind, reason);
            }
            for d in downs {
                d.upstream_terminal(kind, reason);
            }
        }
    }
}

#[derive(Default)]
struct SubscriptionState {
    items: std::collections::VecDeque<String>,
    /// the cancel signal `close` trips — checked BEFORE the buffer
    cancelled: bool,
    /// 0 none, 1 closed, 2 faulted
    terminal: u8,
    reason: String,
    /// `block`-policy backpressure (§4.4): this IS the design's `Paused` state
    /// index. The resume is EAGER — it happens at the `next` that makes room —
    /// which is what the py reference does with no `drain` window declared. A
    /// declared window is refused by this tier's emitter rather than resumed
    /// early.
    paused: bool,
}

struct SubscriptionInner {
    id: u64,
    src: std::sync::Arc<StreamInner>,
    policy: String,
    capacity: usize,
    st: std::sync::Mutex<SubscriptionState>,
    wake: std::sync::Condvar,
}

/// The CONSUMER side: a single-consumer acquisition whose inverse is `close`.
/// `next` parks on the item/terminal/cancel race; `close` trips the cancel
/// signal and wakes the park — synchronously, never waiting for it.
#[derive(Clone)]
pub struct Subscription {
    inner: std::sync::Arc<SubscriptionInner>,
}

impl Subscription {
    fn open(src: std::sync::Arc<StreamInner>, policy: &str, capacity: usize) -> Self {
        let inner = std::sync::Arc::new(SubscriptionInner {
            id: revl_stream_next_id(),
            src: src.clone(),
            policy: policy.to_string(),
            capacity: if capacity == 0 { STREAM_BUFFER_CAPACITY } else { capacity },
            st: std::sync::Mutex::new(SubscriptionState::default()),
            wake: std::sync::Condvar::new(),
        });
        let terminal = {
            let mut st = src.st.lock().unwrap();
            st.subs.push(inner.clone());
            if st.state == 0u8 {
                None
            } else {
                Some((st.state, st.reason.clone()))
            }
        };
        revl_stream_registry(|r| r.subs.push(inner.clone()));
        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() + 1));
        revl_stream_record(String::from("stream.subscribe"));
        // Subscribing to an already-terminal provider terminates at once, so the
        // first `next` cannot park on a provider that is already gone.
        if let Some((state, reason)) = terminal {
            inner.terminate(state, &reason);
        }
        Subscription { inner }
    }

    /// Park until an item, a provider terminal, or the cancel signal.
    /// `Err(reason)` is the `Faulted` terminal; the emitted call site turns it
    /// into an activation failure, so the accumulated prefix — the subscription
    /// bracket included — reverts LIFO.
    pub fn next(&self) -> Result<StreamNext, String> {
        self.inner.next()
    }

    /// The design's state index (§1) as this runtime sees it: `closed` once the
    /// cancel signal is tripped, `paused` while a `block`-policy buffer is full,
    /// `active` otherwise.
    pub fn state(&self) -> &'static str {
        let st = self.inner.st.lock().unwrap();
        if st.cancelled {
            "closed"
        } else if st.paused {
            "paused"
        } else {
            "active"
        }
    }

    /// The bracket inverse: trip the cancel signal, wake the park, detach the
    /// listener, release the slot. Infallible, idempotent, and it NEVER waits
    /// for a parked `next` to drain.
    ///
    /// A DERIVED upstream (a `merge(a, b)` fan-in) is owned by this subscription
    /// rather than by a bracket of its own, so closing here closes it too — and
    /// closing a merge is what detaches it from both sources, which stay on
    /// their own brackets. The LIFO close-order proof is unchanged.
    pub fn close(&self) -> bool {
        let closed = self.inner.close();
        if closed && self.inner.src.kind != "source" {
            self.inner.src.close();
        }
        closed
    }
}

impl SubscriptionInner {
    /// Buffer one item under the declared overflow policy (§4.4). The return is
    /// whether the delivery was ACCEPTED — a `false` is backpressure the
    /// provider sees, never a silent drop. The four arms mirror the py
    /// reference (backends/python/runtime.py `Subscription._deliver`) arm for
    /// arm: `error` faults on a full bounded buffer, `drop_newest` discards the
    /// incoming item, `drop_oldest` evicts the head, `block` refuses and pauses.
    fn deliver(&self, item: &str) -> bool {
        let mut st = self.st.lock().unwrap();
        if st.cancelled || st.terminal != 0u8 {
            return false;
        }
        if st.paused {
            // `block`: the provider is SUSPENDED and stays suspended until this
            // subscription resumes. Refusing here rather than at the capacity
            // check is what makes the pause a state, not a per-item accident.
            return false;
        }
        if st.items.len() < self.capacity {
            st.items.push_back(item.to_string());
            self.wake.notify_all();
            return true;
        }
        if self.policy == "drop_newest" {
            // lossy-tolerant telemetry: discard the INCOMING item. Opted into at
            // `subscribe`, and recorded — loss is never silent.
            drop(st);
            revl_stream_record(format!("stream.drop_newest {}", item));
            return true;
        }
        if self.policy == "drop_oldest" {
            // latest-wins gauges: evict the buffer head, keep the newest item.
            let evicted = st.items.pop_front().unwrap_or_default();
            st.items.push_back(item.to_string());
            self.wake.notify_all();
            drop(st);
            revl_stream_record(format!("stream.drop_oldest {}", evicted));
            return true;
        }
        if self.policy == "block" {
            // the provider suspends until the consumer drains: the delivery is
            // REFUSED (so `emit` returns false and the provider knows) and the
            // subscription enters the reserved `Paused` state. No implicit
            // retry — the provider re-emits once the subscription is Active.
            st.paused = true;
            drop(st);
            revl_stream_record(String::from("stream.paused"));
            return false;
        }
        // backpressure `error` (the default, §4.4): a full bounded buffer is
        // a terminal Faulted(overflow) — deterministic, no silent loss.
        st.terminal = 2u8;
        st.reason = String::from("overflow");
        self.wake.notify_all();
        drop(st);
        revl_stream_record(String::from("stream.overflow"));
        false
    }

    /// Release a `block`-paused provider once the consumer has drained an item.
    /// EAGER, matching the py reference with no `drain` window declared (§4.4);
    /// a declared window is refused by this tier's emitter rather than resumed
    /// early (§8). Called with the state lock already held by `next`.
    fn maybe_resume(&self, st: &mut SubscriptionState) -> bool {
        if !st.paused || st.cancelled || st.items.len() >= self.capacity {
            return false;
        }
        st.paused = false;
        true
    }

    fn terminate(&self, kind: u8, reason: &str) {
        let mut st = self.st.lock().unwrap();
        if st.cancelled || st.terminal != 0u8 {
            return;
        }
        st.terminal = kind;
        st.reason = reason.to_string();
        self.wake.notify_all();
    }

    fn next(&self) -> Result<StreamNext, String> {
        let mut st = self.st.lock().unwrap();
        loop {
            // CANCELLATION-FIRST (§9 Part A): the cancel signal is checked BEFORE
            // the buffer, so a `close` racing a buffered item still wins and a
            // withdrawn owner never observes one more item after teardown began.
            if st.cancelled {
                return Ok(StreamNext::Closed);
            }
            if let Some(item) = st.items.pop_front() {
                // draining may release a `block`-paused provider (§4.4)
                let resumed = self.maybe_resume(&mut st);
                drop(st);
                if resumed {
                    revl_stream_record(String::from("stream.resume"));
                }
                return Ok(StreamNext::Item(item));
            }
            if st.terminal == 2u8 {
                let reason = if st.reason.is_empty() {
                    String::from("faulted")
                } else {
                    st.reason.clone()
                };
                return Err(format!("stream faulted: {}", reason));
            }
            if st.terminal == 1u8 {
                return Ok(StreamNext::Closed);
            }
            // The park. `close` (run by the TEARDOWN thread) and a provider
            // terminal both wake it; nothing else can hold it.
            st = self.wake.wait(st).unwrap();
        }
    }

    fn close(&self) -> bool {
        {
            let mut st = self.st.lock().unwrap();
            if st.cancelled {
                return false;
            }
            st.cancelled = true;
            self.wake.notify_all();
        }
        self.src.detach_sub(self.id);
        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));
        revl_stream_record(String::from("stream.close"));
        true
    }
}

/// Residue probe: unreleased providers plus live (un-closed) subscriptions.
/// Zero after a clean unload proves every bracket inverse ran and no host
/// listener outlived its owner.
pub fn revl_stream_pending() -> usize {
    revl_stream_registry(|r| {
        r.streams
            .iter()
            .filter(|s| !s.st.lock().unwrap().released)
            .count()
            + r.subs
                .iter()
                .filter(|s| !s.st.lock().unwrap().cancelled)
                .count()
    })
}

/// Live (un-closed) subscriptions.
pub fn revl_stream_live_subscriptions() -> usize {
    revl_stream_registry(|r| {
        r.subs
            .iter()
            .filter(|s| !s.st.lock().unwrap().cancelled)
            .count()
    })
}

/// The providers this process opened, in opening order, so a scenario can drive
/// one from ANOTHER thread — the rust mirror of the py reference's
/// `Stream.sources()`.
pub fn revl_stream_providers() -> Vec<Stream> {
    revl_stream_registry(|r| {
        r.streams
            .iter()
            .map(|inner| Stream {
                inner: inner.clone(),
            })
            .collect()
    })
}

/// Clear the provider/subscription registry (call between scenarios).
pub fn revl_stream_reset() {
    revl_stream_registry(|r| {
        r.streams.clear();
        r.subs.clear();
        r.marks.clear();
    });
}
'''.splitlines()


# item 130 Slice 5 — the typed-EVENT half of the stream runtime (§6). A faithful
# mirror of backends/python/runtime.py's `EventContract`/`_json_schema_error` and
# the go tier's `_STREAM_EVENT_PREAMBLE`, spelt for Rust on `serde_json` (already
# a dependency of every emitted crate, so this adds no dependency).
#
# An event is a `Stream[T]` element with a contract, so this holds exactly the
# two things events add over the stream protocol and nothing else: the SCHEMA
# every delivered item is validated against before the body runs, and the bounded
# window of recently admitted KEYS that collapses a redelivery. Everything else —
# the subscription bracket, the cancellation-first `next`, the terminal handling,
# the LIFO teardown — is the Slice 3/4 machinery, untouched.
#
# This tier reports failure as `Err(String)`, the same shape `next` already
# returns, so a schema violation is a `Faulted` by another name: the emitted call
# site maps it into a `cordis::CordisError` and propagates it UNCAUGHT, which
# fails the activation and reverts the prefix LIFO with the subscription bracket
# on it (§6, A8). A duplicate is the `Ok(false)` the loop `continue`s on. Every
# decision is traced (`event.<name> admit` / `event.<name> duplicate`), so a
# collapsed duplicate is observable rather than silent.
_STREAM_EVENT_HOST_RUST = r'''
// ---- typed events: the schema-and-dedup contract (item 130 Slice 5, §6) ----

/// The JSON type name for a decoded value, mirroring py's `type(value).__name__`
/// for the names the derived schema's `type` keyword uses.
fn _revl_json_type_name(v: &serde_json::Value) -> &'static str {
    match v {
        serde_json::Value::Null => "null",
        serde_json::Value::Bool(_) => "boolean",
        serde_json::Value::Number(_) => "number",
        serde_json::Value::String(_) => "string",
        serde_json::Value::Array(_) => "array",
        serde_json::Value::Object(_) => "object",
    }
}

/// Mirrors py's `_json_type_ok`: `integer` accepts a number with no fractional
/// part (serde_json keeps `5` and `5.0` distinct, and the derived schema's own
/// examples use both spellings).
fn _revl_json_type_ok(value: &serde_json::Value, json_type: &str) -> bool {
    match json_type {
        "object" => value.is_object(),
        "array" => value.is_array(),
        "string" => value.is_string(),
        "integer" => match value {
            serde_json::Value::Number(n) => {
                n.is_i64() || n.is_u64() || n.as_f64().map(|f| f.fract() == 0.0).unwrap_or(false)
            }
            _ => false,
        },
        "number" => value.is_number(),
        "boolean" => value.is_boolean(),
        "null" => value.is_null(),
        _ => true,
    }
}

/// Validate a decoded JSON value against the derived JSON-Schema subset the revl
/// mapping emits (item 257, §3) — the same subset an event's derived schema uses,
/// and a faithful mirror of backends/python/runtime.py `_json_schema_error`:
/// primitive `type`, `const`, `enum`, `nullable`, `properties`/`required`/
/// `additionalProperties` (bool or schema), `items`, and a discriminated
/// `oneOf`. Returns the FIRST violation, or `None` when the value conforms. No
/// `$ref` (cyclic types are refused), so the walk is finite.
fn _revl_json_schema_error(value: &serde_json::Value, schema: &serde_json::Value,
                           path: &str) -> Option<String> {
    let s = match schema.as_object() {
        Some(o) => o,
        None => return None,
    };
    if let Some(c) = s.get("const") {
        if value != c {
            return Some(format!("{}: expected const {}, got {}", path, c, value));
        }
        return None;
    }
    if let Some(e) = s.get("enum") {
        let found = e
            .as_array()
            .map(|arms| arms.iter().any(|arm| arm == value))
            .unwrap_or(false);
        if !found {
            return Some(format!("{}: {} is not one of {}", path, value, e));
        }
        return None;
    }
    if let Some(o) = s.get("oneOf") {
        let matches = o
            .as_array()
            .map(|arms| {
                arms.iter()
                    .filter(|arm| _revl_json_schema_error(value, arm, path).is_none())
                    .count()
            })
            .unwrap_or(0);
        if matches == 1 {
            return None;
        }
        if matches == 0 {
            return Some(format!(
                "{}: value matches no arm of the union (a well-formed value \
names exactly one constructor)",
                path
            ));
        }
        return Some(format!(
            "{}: value is ambiguous, matching {} union arms",
            path, matches
        ));
    }
    if s.get("nullable").and_then(|n| n.as_bool()).unwrap_or(false) && value.is_null() {
        return None;
    }
    let json_type = s.get("type").and_then(|t| t.as_str());
    if let Some(jt) = json_type {
        if !_revl_json_type_ok(value, jt) {
            return Some(format!(
                "{}: expected type {:?}, got {}",
                path,
                jt,
                _revl_json_type_name(value)
            ));
        }
    }
    if json_type == Some("object") || value.is_object() {
        let obj = match value.as_object() {
            Some(o) => o,
            None => return None,
        };
        let empty = serde_json::Map::new();
        let props = s
            .get("properties")
            .and_then(|p| p.as_object())
            .unwrap_or(&empty);
        for rn in s
            .get("required")
            .and_then(|r| r.as_array())
            .map(|v| v.as_slice())
            .unwrap_or(&[])
        {
            if let Some(name) = rn.as_str() {
                if !obj.contains_key(name) {
                    return Some(format!("{}: missing required property {:?}", path, name));
                }
            }
        }
        let extra = s.get("additionalProperties");
        for (key, item) in obj {
            if let Some(ps) = props.get(key) {
                if let Some(err) = _revl_json_schema_error(item, ps, &format!("{}.{}", path, key))
                {
                    return Some(err);
                }
            } else if let Some(ex) = extra {
                if ex.as_bool() == Some(false) {
                    return Some(format!("{}: unexpected property {:?}", path, key));
                } else if ex.is_object() {
                    if let Some(err) = _revl_json_schema_error(item, ex, &format!("{}.{}", path, key))
                    {
                        return Some(err);
                    }
                }
            }
        }
    }
    if json_type == Some("array") {
        if let (Some(arr), Some(items)) = (value.as_array(), s.get("items").filter(|i| i.is_object()))
        {
            for (i, item) in arr.iter().enumerate() {
                if let Some(err) =
                    _revl_json_schema_error(item, items, &format!("{}[{}]", path, i))
                {
                    return Some(err);
                }
            }
        }
    }
    None
}

/// The contract half of a typed event (design §6): the SCHEMA every delivered
/// item is checked against before the handler body runs, and the bounded window
/// of recently admitted KEYS that collapses a redelivery. The dedup memory is a
/// fixed-size LRU of key values, CONSTANT per handler, so it is not the per-item
/// accumulation §4.7 refuses; being bounded also bounds what it claims — a
/// redelivery further apart than the window runs the handler again (a collapse,
/// not a durable exactly-once claim, which needs the §4.5 durable cursor).
pub struct EventContract {
    name: String,
    schema: serde_json::Value,
    key: String,
    window: usize,
    /// admitted keys, oldest first (a bounded LRU)
    seen: Vec<serde_json::Value>,
}

impl EventContract {
    /// Check one delivered item against the contract: `Ok(true)` to run the body,
    /// `Ok(false)` to collapse a duplicate, `Err(reason)` to FAULT on a schema
    /// violation. Validation comes FIRST: the key read below is only sound
    /// because the schema already proved the item is an object carrying that
    /// field, so no malformed item reaches the dedup table (or the body) at all.
    pub fn admit(&mut self, item: &str, where_: &str) -> Result<bool, String> {
        let v: serde_json::Value = serde_json::from_str(item).map_err(|e| {
            format!("{}: event {} item is not a JSON value: {}", where_, self.name, e)
        })?;
        if let Some(err) = _revl_json_schema_error(&v, &self.schema, "$") {
            return Err(format!(
                "{}: event {} item failed its schema: {}",
                where_, self.name, err
            ));
        }
        let key = v.get(&self.key).cloned().unwrap_or(serde_json::Value::Null);
        if let Some(pos) = self.seen.iter().position(|k| *k == key) {
            let k = self.seen.remove(pos);
            self.seen.push(k); // move-to-end: most-recently seen
            revl_stream_record(format!("event.{} duplicate", self.name));
            return Ok(false);
        }
        self.seen.push(key);
        while self.seen.len() > self.window {
            self.seen.remove(0);
        }
        revl_stream_record(format!("event.{} admit", self.name));
        Ok(true)
    }
}

impl Stream {
    /// The per-handler contract an `on <Event> as … in <sub>` opens (item 130
    /// Slice 5). One per handler, built ONCE before the loop — never per
    /// delivered item, which is what keeps the dedup memory constant in the
    /// length of the stream. The schema arrives as its JSON text and is decoded
    /// once here.
    pub fn contract(name: &str, schema_json: &str, key: &str, window: usize) -> EventContract {
        EventContract {
            name: name.to_string(),
            schema: serde_json::from_str(schema_json).unwrap_or(serde_json::Value::Null),
            key: key.to_string(),
            window: if window < 1 { 1 } else { window },
            seen: Vec::new(),
        }
    }
}
'''.splitlines()


def _stream_event_host_rust() -> list[str]:
    """The typed-event contract runtime (item 130 Slice 5), emitted only for a
    document that holds an `on <Event> as … in <sub>` handler.

    No secret-mode pass here: unlike `revl_stream_record`'s `stream.emit {item}`
    path, every mark this block writes names the EVENT and its KEY WINDOW
    position, never a delivered item's contents, and the schema is derived from
    the declared type, not from data."""
    return _STREAM_EVENT_HOST_RUST


def _uses_stream_event(ir: dict) -> bool:
    """True when the document holds an `on <Event> as … in <sub>` handler — the
    only thing that needs the `EventContract` runtime. A plain `every … in`
    program carries no `event` key and stays byte-identical."""
    for comp in ir.get("components") or []:
        for step in comp.get("body") or []:
            if step.get("step") == "stream-iter" and step.get("event") is not None:
                return True
    return False


def _binds(component: dict) -> list[str]:
    return [s["bind"] for s in component.get("body") or [] if s.get("step") == "let-effect"]


def _refuse_unlowered_stream_surface(node, tier: str) -> None:
    """Refuse the item-130 Slice 2 surface this blocking tier does not lower.

    Slice 2 arrived on this tier in two landings and only one thing outlived
    them. The derived combinator chain (`map`/`filter`/`take`) IS lowered now,
    as derived stream links inside the subscription's acquisition (see
    `_stream_chain`), and so are all four §4.4 backpressure policies:
    `drop_newest`, `drop_oldest` and `block` mirror the py reference's
    `Subscription._deliver` arm for arm, with `block` resuming EAGERLY at the
    `next` that makes room, which is what the reference does when no window is
    declared.

    What is left is the `drain` WINDOW, and it must stay refused — but not for
    the reason this refusal used to give. It said "the deterministic test clock,
    which this tier does not carry", and that has been false since item 57
    landed: `revl_clock_advance` is right here in this file, and the go tier now
    lowers the window against its own equivalent.

    The reason that DOES hold is narrower and specific to rust: this tier's
    clock is `thread_local!`, deliberately, so parallel `cargo test` threads
    never share one. A drain window is armed by whichever thread the PROVIDER
    emits on, and `advance` is driven by the consumer's — two different threads
    in every scenario this tier runs (see backends/rust/scenarios/stream.rs,
    where each provider is driven from a `std::thread::spawn`). A window armed
    on one thread is invisible to the other, so a lowered window would never
    fire at all and the provider would stay suspended forever. That is a worse
    failure than the early resume the old text feared, and it is exactly the
    silent divergence a refusal exists to prevent. Lowering it here needs a
    window clock the whole PROCESS shares, which this tier does not have and
    which the thread-local design is a deliberate choice against.

    §4.5's `replay(…)` is the other one, and it is refused for a reason of its
    own rather than for the clock. Replay is a DURABILITY claim, and the half
    that makes it worth anything is §4.9's: a durable cursor is what turns a
    crashed subscription from residue into a re-issuable descriptor, and that
    recovery surface is the WAL's, which lives on the py reference tier. A tier
    that emitted a subscription while silently dropping the backlog would
    deliver only live items and call it replay. Refused at the provider's
    declaration as well as at the consumer's request, because a declared backlog
    nothing holds is the same vacuous claim one end earlier."""
    if node.get("replay"):
        raise EmitError(
            f"a stream `replay(…)` is not lowered on the {tier} tier; replay is "
            "a durability claim — the provider holds the backlog, and a durable "
            "cursor is what makes a crashed subscription reconstructible rather "
            "than residue — and that recovery surface is the py reference "
            "tier's (item 130 §4.5, §4.9) — try `--backend py`")
    if node.get("drain") is not None:
        raise EmitError(
            f"a `drain` window is not lowered on the {tier} tier; the `block` "
            "policy itself IS lowered here with the EAGER resume (the provider "
            "un-pauses at the `next` that makes room, exactly what the py "
            "reference does with no window declared), but a declared window "
            "resumes on the clock coeffect, and this tier's clock is "
            "THREAD-LOCAL so parallel `cargo test` threads never share one. The "
            "window would be armed by the provider's thread and advanced by the "
            "consumer's, so it would never fire and the provider would stay "
            "suspended forever (item 130 §8) — try `--backend py`, or "
            "`--backend go`, which carries a process-wide clock and does lower "
            "the window")


def _stream_head(node, ctx, rename) -> str:
    """The stream a `subscribe` acquires: a plain source, or a `merge(a, b)`
    fan-in (item 130 Slice 3). Recursive — a merged stream is itself a stream.

    The fan-in BORROWS its sources: each is a live `Arc<Stream>` activation bind
    the component still needs afterwards (its own `undo`, the provide struct), so
    moving one here would be a use-after-move. `&Arc<Stream>` deref-coerces to
    `&Stream`. Every link is a DERIVED stream owned by the subscription, so
    `close` unwinds the whole chain off the ONE bracket the subscribe registers
    and each plain source is left to its own."""
    if isinstance(node, dict) and node.get("kind") == "stream-merge":
        args = ", ".join("&" + _stream_head(src, ctx, rename)
                         for src in node.get("sources") or [])
        return f"Stream::merge({args})"
    return _render_expr(node, ctx, rename)


def _stream_stage_arrow(stage: dict, ctx, rename) -> str:
    """Render ONE combinator's pure transform as a Rust closure over the tier's
    stream item (item 130 Slice 2, rule 3.5).

    Stream items are `String` on this tier — the same type `StreamNext::Item`
    binds in an `every … in` loop — so the transform's parameter is spelled
    against that and nothing has to be inferred. The purity of the body is the
    FRONTEND's guarantee (lower.py refuses a stage whose transform reaches an
    effect or a suspension), so this renders a plain expression, never a
    bracket."""
    fn = stage.get("fn") or {}
    params = fn.get("params") or []
    if fn.get("kind") != "arrow" or len(params) != 1:
        raise EmitError(
            f"a `{stage.get('stage')}` combinator needs a one-parameter pure "
            "arrow on the cordis-rs tier (item 130 rule 3.5)")
    name = _ident(params[0], "binding")
    ret = "bool" if stage.get("stage") == "filter" else "String"
    # the parameter SHADOWS any component capture of the same name: the overlay
    # is what stops `map(pool => …)` from rendering the captured `self.pool`.
    inner = dict(rename or {})
    inner[params[0]] = name
    body = _render_expr(fn.get("body"), ctx, inner)
    return f"|{name}: String| -> {ret} {{ {body} }}"


def _stream_chain(head, stages, ctx, rename) -> str:
    """The `subscribe` head wrapped in its derived-stream combinator chain
    (item 130 Slice 2, §1).

    Left to right, so `src.filter(p).map(f)` filters first and the LAST link is
    the subscription's immediate upstream — the same nesting the py reference
    builds from its `stages=[…]` list, so the two tiers agree item for item.
    Every link is DERIVED and owned by the subscription, so the whole chain
    unwinds off the ONE bracket the `subscribe` registers."""
    out = _stream_head(head, ctx, rename)
    for stage in stages:
        kind = stage.get("stage")
        if kind == "take":
            count = stage.get("count")
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise EmitError(
                    f"`take` needs a positive whole count, got {count!r}")
            out = f"Stream::take(&{out}, {count}usize)"
        elif kind in ("map", "filter"):
            arrow = _stream_stage_arrow(stage, ctx, rename)
            out = f"Stream::{kind}(&{out}, {arrow})"
        else:  # pragma: no cover — the parser admits exactly three combinators
            raise EmitError(f"unknown stream combinator {kind!r}")
    return out


def _subscription_binds(component: dict) -> set:
    """Activation binds holding a `subscribe` bracket's subscription (item 130)."""
    return {s.get("bind") for s in component.get("body") or []
            if s.get("step") == "let-effect"
            and (s.get("acquire") or {}).get("kind") == "subscribe"}


def _is_stream_next(expr, env) -> bool:
    """True for `<sub>.next()` where `<sub>` names a subscription bind."""
    if not isinstance(expr, dict) or expr.get("kind") != "call":
        return False
    if expr.get("method") != "next":
        return False
    target = expr.get("target") or {}
    name = target.get("id") or target.get("name")
    return name in _subscription_binds(getattr(env, "component", {}) or {})


def _has_config(component: dict) -> bool:
    return bool(component.get("config"))


# The plugin closure's local `config` may be *partially moved* by an effect
# closure that captures a config field (`move || { .. config.tag .. }`), so a
# later `config.clone()` at a provide-construction site would fail (E0382). The
# provide struct is therefore built from a full clone taken up front, before any
# effect runs — this is the name of that binding.
_PROVIDE_CONFIG_LOCAL = "__revl_provide_config"


def _references_config(node: object) -> bool:
    """Does this IR subtree read component config (a `config` expression node)?"""
    if isinstance(node, dict):
        if node.get("kind") == "config":
            return True
        return any(_references_config(v) for v in node.values())
    if isinstance(node, list):
        return any(_references_config(v) for v in node)
    return False


def _provision_methods(component: dict, key: str) -> list:
    provide = next(
        (s for s in component.get("body") or []
         if s.get("step") == "provide" and s.get("name") == key),
        None,
    )
    return (provide or {}).get("methods") or []


def _provision_uses_config(component: dict, key: str) -> bool:
    """Does provision `key`'s method surface read config? Only then does its
    provide struct need to capture config — capturing it unconditionally would
    both add dead fields and force a `config.clone()` that races effect closures
    which partially move config (the Worker scenario)."""
    return _has_config(component) and any(
        _references_config(m) for m in _provision_methods(component, key)
    )


def _component_provide_uses_config(component: dict) -> bool:
    return _has_config(component) and any(
        _provision_uses_config(component, key)
        for key in (component.get("provides") or {})
    )


def _config_struct_field(component: dict, key: str) -> list[str]:
    """The provide-struct field capturing component config, so a provide-method
    body can read `self.config.<field>` — `config` is otherwise not in method
    scope (E0425). Empty unless this provision's methods read config."""
    if not _provision_uses_config(component, key):
        return []
    cname = _ident(component.get("name"), "component")
    return [f"    config: {cname}Config,"]


def _config_ctor_field(component: dict, key: str) -> list[str]:
    """The struct-construction fragment for the captured config field, sourced
    from the up-front clone (`_PROVIDE_CONFIG_LOCAL`) so it survives any effect
    closure that partially moved the plugin's local `config`."""
    if not _provision_uses_config(component, key):
        return []
    return [f"config: {_PROVIDE_CONFIG_LOCAL}.clone()"]


def _emit_provide_config_local(component: dict, indent: int) -> list[str]:
    """The up-front `let __revl_provide_config = config.clone();`, emitted right
    after config application (before any effect) when a provision captures config."""
    if not _component_provide_uses_config(component):
        return []
    return [f"{'    ' * indent}let {_PROVIDE_CONFIG_LOCAL} = config.clone();"]


# Acquisition kinds that bind a shared RESOURCE, not a value: a host object's
# verbs borrow it (`Map.new()`, `Pool.open(..)`), a spawn binds a live-instance
# handle, a subscription binds the stream it pulls from. Each stays `Arc`-held.
_RESOURCE_ACQUIRE_KINDS = frozenset({"host", "spawn", "subscribe"})


def _held_bind_type(env: "_Env", bind: str) -> str | None:
    """The Rust type of a `let`-effect bind held BY VALUE, or None for a bind
    held as `Arc<..>` (issues #1920, #1931).

    A host acquisition (`Map.new()`, `Pool.open(..)`) is a shared resource
    whose verbs borrow it, so it is held as `Arc<Host>`, and so are a spawn
    handle, a subscription and the result-declared host CAS (`Arc<bool>`).
    Every other acquisition EVALUATES to a value: an `extern acquire` handle,
    a module fn's result, a required-service call's return. Wrapping it in
    `Arc` typed the capture with the `Arc<Value>` fallback and handed an undo
    an `Arc` where the value was declared, so the crate did not build. It is
    held by value, typed by what the acquisition evaluates to (the same
    inference a provide-method `let` takes), and every capture clones it. An
    acquisition whose type cannot be named keeps the `Arc` form."""
    for s in env.component.get("body") or []:
        if s.get("step") == "let-effect" and s.get("bind") == bind:
            acquire = s.get("acquire") or {}
            if acquire.get("kind") in _RESOURCE_ACQUIRE_KINDS or _is_map_cas(acquire):
                return None
            surface = _provide_let_type(env, acquire, env.v3_ctx())
            if not isinstance(surface, str) or surface in ("", "Unit"):
                return None
            return _rust_type(surface, env.types)
    return None


def _bind_field_type(env: "_Env", bind: str, map_values: dict[str, str] | None) -> str:
    """A provider struct's field for an activation bind: the value's type when
    it is held by value, or `Arc<host>` for a shared resource."""
    held = _held_bind_type(env, bind)
    if held is not None:
        return held
    return f"Arc<{_host_of(env.component, bind, map_values)}>"


def _host_of(component: dict, bind: str, map_values: dict[str, str] | None = None) -> str:
    for s in component.get("body") or []:
        if s.get("step") == "let-effect" and s.get("bind") == bind:
            acquire = s.get("acquire") or {}
            # A `spawn` acquisition binds a live-instance handle, not a host
            # resource: the binding's type is the emitted `RevlSpawnHandle`,
            # so a provide-method that captures it can call `.dispose()`.
            if acquire.get("kind") == "spawn":
                return "RevlSpawnHandle"
            # item 397: a result-declared host CAS binds the atomic `bool`
            # result (`let fresh = Arc::new(ledger.insert_if_absent(...))`), not
            # a host resource, so a provide struct that captures it holds an
            # `Arc<bool>`, never the opaque `Arc<Value>` fallback (E0308).
            if _is_map_cas(acquire):
                return "bool"
            host = (acquire.get("fn") or "").split(".")[0] or "Value"
            # FR-4: the host Map is generic over its value type, learned from
            # the IR's `insert` sites (defaults to the historical `String`).
            if host == "Map" and map_values is not None:
                return f"Map<{map_values.get(bind, 'String')}>"
            return host
    return "Value"


# ---------------------------------------------------------------------------
# FR-4: the host Map's value type, learned from the IR (docs/v2.0-roadmap.md
# item 77(c)).  The frontend types a Map by its value parameter — every
# `store.insert(k, v)` names the map's value type — so the emitter carries it
# into the generic `Map<V>` it emits: provider-struct fields become
# `Arc<Map<Vec<Msg>>>` and the constructor becomes `Map::<Vec<Msg>>::new()`.
# This is a *tiny* oracle for the shapes an `insert` value takes in practice
# (a parameter, a literal, a list, a stdlib result like `push`, a free-fn or
# required-service call, a record literal, an ADT case).  Anything it cannot
# prove stays `None` and the emitter falls back to `String` — the historical
# surface — so String-valued maps keep emitting byte-identically.
# ---------------------------------------------------------------------------


def _map_value_expr_type(node: dict, var_types: dict, env: _Env) -> str | None:
    """Best-effort *surface* type of an expression for Map value inference."""
    if not isinstance(node, dict):
        return None
    kind = node.get("kind")
    if kind in ("name", "var"):
        return var_types.get(node.get("id") or node.get("name"))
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
    if kind in ("format", "interp"):
        return "Str"
    if kind == "list":
        items = node.get("items") or []
        if not items:
            return None  # an untyped `[]` pins nothing
        first = _map_value_expr_type(items[0], var_types, env)
        if first is None:
            return None
        return f"List[{first}]"
    if kind == "builtin":
        method = node.get("method")
        args = node.get("args") or []
        # `push` returns the receiver list extended by its argument, so the
        # result's element type is the argument's type even when the receiver
        # (e.g. a `store.get(k) ?? []` binding) has no known surface type.
        if method == "push" and args:
            elem = _map_value_expr_type(args[0], var_types, env)
            if elem is not None:
                return f"List[{elem}]"
        if method in ("length", "charCodeAt", "codepoint_at", "indexOf",
                      "to_int"):
            return "Int"
        if method in ("charAt", "join", "repeat", "to_str", "to_char",
                      "slice"):
            return "Str"
        if method == "split":
            return "List[Str]"
        if method == "concat":
            return _map_value_expr_type(node.get("target"), var_types, env)
        return None
    if kind == "fn":
        # free-function call: the declared return type
        name = node.get("name")
        for fn in env.functions:
            if fn.get("name") == name:
                return fn.get("returns")
        return None
    if kind == "call":
        target = node.get("target")
        if isinstance(target, dict) and target.get("kind") == "req":
            service_name = (env.component.get("requires") or {}).get(target.get("name"))
            if service_name is not None:
                service = env.services.get(service_name)
                if service is not None:
                    decl = ((service.get("methods") or {})
                            .get(node.get("method") or "") or {})
                    return decl.get("returns")
        return None
    if kind == "record":
        try:
            return env.v3_ctx().record_type_for_fields(
                [k for k, _ in node.get("fields") or []])
        except EmitError:
            return None
    if kind == "adt":
        # lowered ADT construction carries its type on the node
        return node.get("type")
    if kind == "bin" and node.get("op") == "??":
        # `a ?? b` with an unknown left (a host `get`) is circular — the map
        # value type is exactly what we are learning; use the right side only
        # when it types concretely (a literal fallback).
        right = _map_value_expr_type(node.get("right"), var_types, env)
        if right is not None and "Never" not in right:
            return right
        return None
    return None


# Map verbs that write a value at arg[1]; each pins the host Map's value type V.
# Inferring V from ANY writer (not the literal name "insert") lets a CAS-only
# writer (`insert_if_absent`, item 397) pin a concrete V instead of the String
# default (item 402).
_MAP_VALUE_WRITERS = ("insert", "insert_if_absent")

# item 397: the compare-and-set host verb whose bound result is a `bool` and
# whose site-spelled undo is registered only when the CAS actually inserted.
_MAP_CAS_VERBS = ("insert_if_absent",)


def _is_map_cas(acquire) -> bool:
    """Whether a lowered acquisition node is a result-guarded map CAS."""
    return (isinstance(acquire, dict) and acquire.get("kind") == "call"
            and acquire.get("method") in _MAP_CAS_VERBS)


def _map_expr_inserts(node, bind: str, var_types: dict, env: _Env,
                      candidates: list[str]) -> None:
    """Collect candidate value types from any map value-writing call
    (`insert`, `insert_if_absent`, ...) on `bind` anywhere in an expression;
    recurses into sub-expressions."""
    if not isinstance(node, dict):
        return
    if node.get("kind") == "call":
        target = node.get("target")
        if (isinstance(target, dict) and target.get("kind") == "name"
                and target.get("id") == bind
                and node.get("method") in _MAP_VALUE_WRITERS):
            args = node.get("args") or []
            if len(args) >= 2:
                t = _map_value_expr_type(args[1], var_types, env)
                if t is not None and "Never" not in t:
                    candidates.append(t)
        for arg in node.get("args") or []:
            _map_expr_inserts(arg, bind, var_types, env, candidates)
        _map_expr_inserts(target, bind, var_types, env, candidates)
        return
    for value in node.values():
        if isinstance(value, list):
            for item in value:
                _map_expr_inserts(item, bind, var_types, env, candidates)
        elif isinstance(value, dict):
            _map_expr_inserts(value, bind, var_types, env, candidates)


def _map_insert_candidates(step: dict, bind: str, var_types: dict, env: _Env,
                           candidates: list[str]) -> None:
    """Walk one component-body step for `insert` calls on `bind`."""
    kind = step.get("step")
    if kind in ("effect", "let-effect"):
        _map_expr_inserts(step.get("acquire"), bind, var_types, env, candidates)
        _map_expr_inserts(step.get("undo"), bind, var_types, env, candidates)
        for nested in step.get("setup") or []:
            _map_insert_candidates(nested, bind, var_types, env, candidates)
    elif kind in ("let", "assign"):
        _map_expr_inserts(step.get("value"), bind, var_types, env, candidates)
    elif kind == "return":
        _map_expr_inserts(step.get("expr"), bind, var_types, env, candidates)
    elif kind == "if":
        for nested in step.get("then") or []:
            _map_insert_candidates(nested, bind, var_types, env, candidates)
        for nested in step.get("else") or []:
            _map_insert_candidates(nested, bind, var_types, env, candidates)


def _map_value_rust_type(env: _Env, bind: str) -> str | None:
    """The Rust value type of a host Map binding, learned from its `insert`
    call sites across the whole component (activation body + every provide
    method). `None` when no site pins a concrete type — the emitter then
    falls back to `String` (the historical surface)."""
    candidates: list[str] = []
    for step in env.component.get("body") or []:
        if step.get("step") == "provide":
            service = env.services.get(step.get("service") or "")
            if service is None:
                continue
            for method in step.get("methods") or []:
                var_types = {
                    p.get("name"): p.get("type")
                    for p in ((service.get("methods") or {})
                              .get(method.get("name") or "", {})).get("params") or []
                }
                for body_step in method.get("body") or []:
                    _map_insert_candidates(body_step, bind, var_types, env, candidates)
        else:
            _map_insert_candidates(step, bind, {}, env, candidates)
    if not candidates:
        return None
    distinct: list[str] = []
    for t in candidates:
        if t not in distinct:
            distinct.append(t)
    # A genuinely mixed map cannot be one revl `Map[Str, V]`; the first
    # concrete candidate (document order) is deterministic, and a real
    # conflict surfaces loudly in rustc at the mismatched `insert`.
    return distinct[0]


def _component_map_values(env: _Env) -> dict[str, str]:
    """bind -> Rust value type for every host Map binding in the component."""
    out: dict[str, str] = {}
    for s in env.component.get("body") or []:
        if s.get("step") != "let-effect":
            continue
        acquire = s.get("acquire") or {}
        if acquire.get("kind") != "host" or not (acquire.get("fn") or "").startswith("Map."):
            continue
        surface = _map_value_rust_type(env, s["bind"])
        out[s["bind"]] = _rust_type(surface, env.types) if surface else "String"
    return out


def _param_type(env: _Env, key: str, mname: str, p: str) -> str:
    service = env.provides[key]
    methods = env.services[service]["methods"]
    for mp in methods.get(mname, {}).get("params", []):
        if mp["name"] == p:
            return mp["type"]
    return "Value"


def _method_return(env: _Env, key: str, mname: str):
    service = env.provides[key]
    return env.services[service]["methods"].get(mname, {}).get("returns")


def _pure_method_statements(env: _Env, method: dict, rename: dict) -> str:
    """A pure method body as Rust statements.

    The result is inlined into `fn name(..) -> T { <here> }`, so a plain
    binding is a `let`, and the trailing `return` step keeps its keyword.
    """
    steps = method.get("body") or []
    # The expression-body fast path only applies to `return <expr>`. A bare
    # `return` (void service op, `{"step": "return", "expr": null}`) has no
    # expression to inline and falls through to the statement path below.
    if (
        len(steps) == 1
        and steps[0].get("step") == "return"
        and steps[0].get("expr") is not None
    ):
        return _expr(steps[0]["expr"], env, rename)

    return " ".join(_rust_render_pure_stmts(steps, env, dict(rename),
                                             method.get("name"),
                                             params=method.get("params") or ()))


def _rust_render_pure_stmts(steps: list, env: _Env, scope: dict,
                            method_name: str | None = None,
                            params=()) -> list[str]:
    """Render a PURE provide-method step list (issue #548) as Rust statement
    strings: bindings, assignments, `return`, and the control-flow forms whose
    bodies are themselves pure. Shared by the pure-method fast path and the
    effectful `_method_body_lines` (a top-level `if`/`while`/`for` may sit
    beside `emit`/`effect` steps, its arms still pure). Rust blocks are
    expression-blocks, so each form is a statement here just as in the fn
    grammar."""
    parts: list[str] = []
    for step in steps:
        kind = step.get("step")
        if kind == "let":
            name = _ident(step.get("name"), "binding")
            scope.pop(name, None)  # a local shadows an outer rename
            parts.append(f"let {'mut ' if step.get('mutable') else ''}"
                         f"{name} = {_expr(step['value'], env, scope)};")
        elif kind == "assign":
            name = _ident(step.get("name"), "binding")
            parts.append(f"{name} = {_expr(step['value'], env, scope)};")
        elif kind == "return":
            expr = step.get("expr")
            parts.append("return;" if expr is None
                         else f"return {_expr(expr, env, scope)};")
        elif kind == "if":
            cond = _expr(step["cond"], env, scope)
            then = " ".join(_rust_render_pure_stmts(
                step.get("then") or [], env, dict(scope), method_name,
                params=params))
            s = f"if {cond} {{ {then} }}"
            if step.get("else"):
                els = " ".join(_rust_render_pure_stmts(
                    step["else"], env, dict(scope), method_name,
                    params=params))
                s += f" else {{ {els} }}"
            parts.append(s)
        elif kind == "while":
            cond = _expr(step["cond"], env, scope)
            body = " ".join(_rust_render_pure_stmts(
                step.get("body") or [], env, dict(scope), method_name,
                params=params))
            parts.append(f"while {cond} {{ {body} }}")
        elif kind == "for":
            bind = _ident(step["bind"], "loop binding")
            inner = dict(scope)
            inner.pop(bind, None)
            # `.iter().cloned()` yields owned `T` without moving the iterable (a
            # param/`self` field may be used again) and keeps the binding a
            # value so the pure body's arithmetic needs no deref. A `List[T]`
            # element is always `Clone` on this tier.
            iterable = _expr(step["iterable"], env, scope)
            body = " ".join(_rust_render_pure_stmts(
                step.get("body") or [], env, inner, method_name,
                params=params))
            parts.append(f"for {bind} in {iterable}.iter().cloned() {{ {body} }}")
        elif kind == "emit":
            # item 458 / issue #721: a BARE `emit` inside an `if`/`else` arm of a
            # provide method. The crossing registers nothing on the activation
            # frame, so it renders exactly as the effectful renderer's bare-emit
            # arm does (`let _ = <call>;`) — params clone into the call so an
            # emission argument does not move a value the rest of the body still
            # reads (E0382, item 114). `emit ... compensate ...` never reaches
            # here: a conditional compensation is refused at lowering, because it
            # WOULD register.
            if step.get("compensate") is not None:  # pragma: no cover
                raise EmitError(
                    f"{env.name}.{method_name}: a conditional `emit ... "
                    f"compensate ...` is not lowerable in the Rust backend")
            arg_scope = dict(scope)
            for param in params:
                arg_scope[param] = f"{_ident(param, 'parameter')}.clone()"
            parts.append("let _ = %s;" % _journal_service_emit(
                step.get("expr"), env, _expr(step['expr'], env, arg_scope)))
        elif kind == "break":
            parts.append("break;")
        elif kind == "continue":
            parts.append("continue;")
        else:
            raise EmitError(
                f"{env.name}.{method_name}: a pure method body admits bindings, "
                f"control flow and a return in the Rust backend, not {kind!r}"
            )
    return parts


def _req_ident(local: str, env: "_Env | None" = None) -> str:
    """A requirement key as a Rust identifier: its local, its provider-struct
    field and its `self.` capture. A key that is a Rust keyword (`box`,
    `type`, `match`) takes the same `_` ladder every other user identifier
    does (`box` -> `box_`), as `_render_expr`'s `req` arm already spells it.
    The STRING key (`ctx.require::<..>("box")`, the inject gate) stays the
    surface spelling (issue #1927).

    `local` is the BINDING a `req` node carries; `env` resolves it to the
    qualified key, whose HOST spelling is the identifier (`acme::greeter` ->
    `acme__greeter`, issue #1914). Without `env` (a caller already holding the
    key) the argument is mangled as it stands."""
    key = local if env is None else env.req_keys.get(local, local)
    return _ident(_host_key(key), "requirement")


def _method_body(env: _Env, method: dict) -> str:
    rename = {b: _self_bind(env, b) for b in _binds(env.component)}
    rename.update({local: f"self.{_req_ident(local, env)}" for local in env.reqs})
    if _has_config(env.component):
        rename["config"] = "self.config"
    return _pure_method_statements(env, method, rename)


def _method_body_pure_new(env: _Env, method: dict) -> str:
    return _pure_method_statements(env, method, _method_scope_rename(env))


_RUST_EFFECTFUL_STEPS = ("effect", "emit", "let-effect")


def _iter_method_steps(steps):
    """Every step of a provide-method body, descending the `if`/`while`/`for`
    arms issue #548 admits. item 458 put a bare `emit` inside an `if` arm, so a
    scan that reads only the top level would miss it and take the pure path."""
    for step in steps or []:
        yield step
        kind = step.get("step")
        if kind == "if":
            yield from _iter_method_steps(step.get("then") or [])
            yield from _iter_method_steps(step.get("else") or [])
        elif kind in ("while", "for"):
            yield from _iter_method_steps(step.get("body") or [])


def _component_has_effectful_methods(component: dict, compensated: dict | None = None) -> bool:
    if _component_ui_scoped(component):
        return True  # issue #1369: a UI scope flushes onto the activation
    for step in component.get("body") or []:
        if step.get("step") != "provide":
            continue
        for method in step.get("methods") or []:
            # issue #1592: a call to an extern that declares its own
            # `compensate`, in any position, registers on the activation frame
            # through `self.ctx`, so the impl needs it.
            if _reaches_declared(method.get("body"), compensated):
                return True
            # `let-effect` (item 397: a method-body host CAS) is effectful
            # too — it registers a guarded inverse on the activation frame.
            if any(body_step.get("step") in _RUST_EFFECTFUL_STEPS
                   for body_step in _iter_method_steps(method.get("body"))):
                return True
    return False


def _component_uses_await(component: dict) -> bool:
    return any(
        step.get("step") == "await"
        for step in component.get("body") or []
    )


def _emit_config_struct(component: dict, out: list[str]) -> str:
    """Emit `<Comp>Config` plus its `Default` implementation.

    Returns the Rust type to pass to `plugin_sync`/`plugin_async` (or `()` when
    the component has no config). The `Default` impl carries IR default values;
    required fields fall back to the zero value for their Rust type.
    """
    fields = component.get("config") or []
    if not fields:
        return "()"
    cname = _ident(component.get("name"), "component")
    out.append("#[derive(Clone)]")
    out.append(f"struct {cname}Config {{")
    for field in fields:
        fname = _ident(field.get("name"), "config field")
        out.append(f"    {fname}: {_rust_type(field.get('type'))},")
    out.append("}")
    out.append("")
    out.append(f"impl Default for {cname}Config {{")
    out.append("    fn default() -> Self {")
    out.append("        Self {")
    for field in fields:
        fname = _ident(field.get("name"), "config field")
        ftype = _rust_type(field.get("type"))
        out.append(
            f"            {fname}: {_config_default_lit(field.get('default'), ftype)},"
        )
    out.append("        }")
    out.append("    }")
    out.append("}")
    out.append("")
    return f"{cname}Config"


def _emit_config_application(component: dict, config_ty: str, indent: int) -> list[str]:
    """Reconstruct the plugin config locally using `..Default::default()`.

    `plugin_sync`/`plugin_async` hand the component a fully-populated
    `Arc<CompConfig>`. Rust struct fields are not optional, so the runtime
    cannot observe "missing" fields; emitting the local construction keeps the
    generated component the single place where `<Comp>Config` is built and
    makes `Default` part of that construction.
    """
    if config_ty == "()":
        return []
    fields = component.get("config") or []
    pad = "    " * indent
    lines = [f"{pad}let config = {config_ty} {{"]
    for field in fields:
        fname = _ident(field.get("name"), "config field")
        lines.append(f"{pad}    {fname}: config.{fname}.clone(),")
    lines.append(f"{pad}    ..Default::default()")
    lines.append(f"{pad}}};")
    return lines


def _method_has_effectful_steps(method: dict) -> bool:
    return any(
        body_step.get("step") in _RUST_EFFECTFUL_STEPS
        for body_step in _iter_method_steps(method.get("body"))
    )


def _self_bind(env: _Env, bind: str) -> str:
    """A provide method's read of an activation bind. A value-held bind
    (issues #1920, #1931) is read through `&self`, so a read of it is a clone;
    a shared resource is an `Arc` whose verbs borrow it."""
    field = _ident(bind, "binding")
    if _held_bind_type(env, bind) is not None:
        return f"self.{field}.clone()"
    return f"self.{field}"


def _method_scope_rename(env: _Env) -> dict[str, str]:
    rename = {b: _self_bind(env, b) for b in _binds(env.component)}
    for req in env.reqs:
        rename[req] = f"self.{_req_ident(req, env)}"
    if _has_config(env.component):
        rename["config"] = "self.config"
    return rename


def _method_undo_rename(env: _Env, method: dict) -> dict[str, str]:
    rename = {b: f"{b}_undo" for b in _binds(env.component)}
    for req in env.reqs:
        rename[req] = f"{req}_undo"
    for param in method.get("params") or []:
        rename[param] = f"{param}_undo"
    return rename


def _expr_var_names(node: object, acc: set[str]) -> None:
    """Collect every bare variable name referenced in an IR expression subtree.

    Used to find which method-body locals an `undo`/`compensate` closure reads,
    so exactly those are pre-cloned for the `move` closure (item 114)."""
    if isinstance(node, dict):
        if node.get("kind") in ("var", "name", "req"):
            ident = node.get("id") or node.get("name")
            if ident is not None:
                acc.add(ident)
        for value in node.values():
            _expr_var_names(value, acc)
    elif isinstance(node, list):
        for item in node:
            _expr_var_names(item, acc)


def _acquire_moved_locals(node: object, ctx: "_V3Ctx", acc: set[str]) -> None:
    """Method-body locals the acquire consumes *by value without a clone*.

    Two acquire constructs move a bare local uncloned. One is a host-Map method
    that takes its argument by value — `insert(key, value)` (its `get`/`remove`
    borrow the key, and service-call / record / free-fn arguments are already
    cloned by `_by_value_arg`). The other is `??`, whose sole lowering is
    `<left>.unwrap_or_else(..)`: the operator consumes its left operand whether
    or not the default is taken (issue #1980 — the admitted restored-value
    inverse appends with `(prev ?? []).push(msg)` and its `undo` is a `match
    prev { .. }`, so the undo closure would find `prev` already moved, E0382).
    Those bare-identifier operands are the ones an `undo` that re-reads them
    must clone ahead of (item 114)."""
    if isinstance(node, dict):
        if (node.get("kind") == "bin" and node.get("op") == "??"):
            left = node.get("left")
            if isinstance(left, dict) and left.get("kind") in ("var", "name"):
                ident = left.get("id") or left.get("name")
                if ident is not None:
                    acc.add(ident)
        if node.get("kind") == "call" and "callee" not in node:
            target = node.get("target") or {}
            recv = target.get("id") or target.get("name") or ""
            recv_ty = str(ctx.var_types.get(recv) or "")
            if recv_ty.startswith("Map[") and node.get("method") not in ("get", "remove"):
                for arg in node.get("args") or []:
                    if isinstance(arg, dict) and arg.get("kind") in ("var", "name"):
                        ident = arg.get("id") or arg.get("name")
                        if ident is not None:
                            acc.add(ident)
        for value in node.values():
            _acquire_moved_locals(value, ctx, acc)
    elif isinstance(node, list):
        for item in node:
            _acquire_moved_locals(item, ctx, acc)


def _undo_reclone_locals(acquire_node: object, undo_node: object,
                         body_locals: set[str], ctx: "_V3Ctx") -> set[str]:
    """Method-body locals an `undo`/`compensate` closure reads *and* the paired
    acquire consumed by value — exactly the locals the move closure would find
    already moved (E0382). Empty when there is no undo."""
    if undo_node is None:
        return set()
    undo_refs: set[str] = set()
    _expr_var_names(undo_node, undo_refs)
    moved: set[str] = set()
    _acquire_moved_locals(acquire_node, ctx, moved)
    return undo_refs & moved & body_locals


def _bare_param(node: object, method: dict) -> str | None:
    """The parameter `node` names when it is a bare reference to one, else None
    (issue #1723). A body `let` cannot rebind a parameter (the checker refuses
    `k` "already bound"), so a name in `params` is the parameter itself."""
    if not isinstance(node, dict) or node.get("kind") not in ("var", "name"):
        return None
    ident = node.get("id") or node.get("name")
    return ident if ident in (method.get("params") or []) else None


def _method_undo_clones(env: _Env, method: dict, out: list[str], indent: int) -> None:
    pad = "    " * indent
    for bind in _binds(env.component):
        out.append(f"{pad}let {bind}_undo = self.{_ident(bind, 'binding')}.clone();")
    for req in env.reqs:
        out.append(f"{pad}let {req}_undo = self.{_req_ident(req, env)}.clone();")
    for param in method.get("params") or []:
        out.append(f"{pad}let {param}_undo = {_ident(param, 'parameter')}.clone();")


def _provide_let_type(env: _Env, value: object, ctx: "_V3Ctx") -> str | None:
    """Surface type of a `let` right-hand side inside a provide-method body.

    Extends `_v3_infer_type` (the item-101 mechanism — var alias / ADT /
    free-fn return / list / Str-Float-certain) with the one source that only
    exists in a provide body and never in a pure 2.0 fn: a *required-service
    method call* (`let answer = model.complete(seed)`). Its declared return type
    is read from the service signature, so a later by-value use of the local —
    an emit/effect through a record or a service-call argument — clones instead
    of moving it (E0382, roadmap item 114). Conservative like `_v3_infer_type`:
    it names a type only when the call resolves to a declared method return."""
    inferred = _v3_infer_type(value, ctx)
    if inferred is not None:
        return inferred
    if isinstance(value, dict) and value.get("kind") == "call" and "callee" not in value:
        target = value.get("target") or {}
        method = value.get("method")
        if target.get("kind") == "req":
            service = env.reqs.get(target.get("name"))
            if service and service in env.services:
                methods = env.services[service].get("methods") or {}
                return (methods.get(method) or {}).get("returns")
    return None


def _ui_scoped_method_body(env: "_Env", method: dict, scope: tuple, ret: str,
                           out: list[str]) -> None:
    """A provide method that runs in a UI scope (issue #1369): open the
    scope, run the body under `catch_unwind`, and close the scope over the
    outcome, which settles a failed unit and flushes everything else onto the
    activation. The body is the ordinary method body, one level deeper."""
    name, settles = scope
    out.append(f"        let _revl_ui = RevlUiScope::new({_string(name)}, "
               f"{'true' if settles else 'false'});")
    out.append("        let _revl_out = std::panic::catch_unwind("
               f"std::panic::AssertUnwindSafe(|| -> {ret} {{")
    env.v3_ctx().ui_scope = "_revl_ui"
    try:
        _method_body_lines(env, method, out, indent=3)
    finally:
        env.v3_ctx().ui_scope = None
    out.append("        }));")
    out.append("        _revl_ui.close(&self.ctx, _revl_out)")


def _registers_under_control(step: dict) -> bool:
    """Whether an `if` step holds a registering bracket (`effect`/`let-effect`)
    in one of its arms (issue #3339). Such an arm renders through the method
    step renderer, which owns the registration; an arm that registers nothing
    keeps the shared pure renderer, so its output is unchanged."""
    return any(inner.get("step") in ("effect", "let-effect")
               for arm in ("then", "else")
               for inner in _iter_method_steps(step.get(arm)))


def _method_body_lines(env: _Env, method: dict, out: list[str], indent: int,
                       steps: list | None = None, rename: dict | None = None,
                       body_locals: set | None = None, prefix: str = "") -> None:
    """Lower effect/emit/return steps in a provide-method body.

    Effectful methods get an `Arc<Context>` on the impl struct, so the method
    keeps the plain service-trait signature and effect registration is fire and
    forget (`let _ = self.ctx.effect(...)`), matching the TS backend's
    `ctx.effect(() => ...)` which also cannot propagate a Rust `Result` through
    a non-`Result` method signature.

    The keyword arguments render one arm of an `if` that registers (issue
    #3339) with its own copy of the scope, so a binding made in the arm does
    not leak past it; *prefix* keeps a registration's label unique across arms
    (`3.then.0`).
    """
    pad = "    " * indent
    if steps is None:
        steps = method.get("body") or []
        rename = _method_scope_rename(env)
        body_locals = set()
    # Method-body locals bound so far (`let key = ...`). A `move` undo closure
    # that reads one must capture a *clone* of it, because the acquire it pairs
    # with may have already consumed the original by value (a host-Map
    # `insert(key, ..)` moves its key without a call-site clone) — item 114.
    for position, step in enumerate(steps):
        index = f"{prefix}{position}" if prefix else position
        kind = step.get("step")
        if kind == "return":
            if step.get("expr") is None:
                out.append(f"{pad}return;")
            else:
                out.append(f"{pad}return {_expr(step['expr'], env, rename)};")
        elif kind == "effect":
            wit = _witnessed_extern_for(env, step.get("acquire"))
            if wit is not None:
                # item 324: a witnessed effect in a provide-method body — the
                # per-tool-call H1 gate. Register the extern's DECLARED inverse
                # as a `transactional` entry on the enclosing component's
                # activation frame (via `revl_teardown_of(&self.ctx)`), NOT as a
                # plain always-replaying bracket. See `_emit_method_witnessed_step`
                # for the disposal-ordering analysis (rust's eager commit means
                # no park-for-drain is needed, unlike py).
                _emit_method_witnessed_step(env, method, step, wit, out, indent)
                continue
            # bracket (acquire): unchanged by item 243/247 — replays on every
            # teardown, clean unload and abort alike (docs/design/
            # teardown-contract.md's "bracket... unchanged" row).
            undo_rename = _method_undo_rename(env, method)
            acquire_rename = dict(rename)
            for param in method.get("params") or []:
                acquire_rename[param] = f"{_ident(param, 'parameter')}.clone()"
            label = _string(f"{env.name}.{method.get('name')}.{kind}.{index}")
            undo_node = step.get("undo")
            acquire_node = step.get("acquire") or step.get("expr")
            _method_undo_clones(env, method, out, indent)
            # Pre-clone into `<l>_undo`, before the acquire runs, each
            # method-body local the undo reads AND the acquire consumes by
            # value (a host-Map `insert(key, ..)` moves its key without a
            # call-site clone), so the move closure owns a copy the acquire's
            # move cannot invalidate (item 114). Locals the acquire only
            # borrows (`prev.push(..)`) or clones stay bare.
            for local in sorted(_undo_reclone_locals(
                    acquire_node, undo_node, body_locals, env.v3_ctx())):
                out.append(f"{pad}let {local}_undo = {_ident(local, 'binding')}.clone();")
                undo_rename[local] = f"{local}_undo"
            acquire = _expr(acquire_node, env, acquire_rename)
            # issue #2009: arm the host-map journal across the acquire and
            # across the inverse (py `Frame._guard`, runtime.py:3690).
            jrn = _bracket_writes_host_map(step)
            if jrn:
                out.append(f"{pad}revl_journal_arm();")
            out.append(f"{pad}let _ = {acquire};")
            if jrn:
                out.append(f"{pad}revl_journal_disarm();")
            undo = _expr(undo_node, env, undo_rename)
            if jrn:
                out.append(
                    f"{pad}let _ = self.ctx.effect({label}, "
                    f"move || {{ revl_journal_arm(); {undo}; revl_journal_disarm(); Ok(()) }});"
                )
            else:
                out.append(
                    f"{pad}let _ = self.ctx.effect({label}, move || {{ {undo}; Ok(()) }});"
                )
        elif kind == "emit":
            acquire_rename = dict(rename)
            for param in method.get("params") or []:
                acquire_rename[param] = f"{_ident(param, 'parameter')}.clone()"
            acquire_node = step.get("expr")
            env.v3_ctx().declared_skip = acquire_node
            acquire = _expr(acquire_node, env, acquire_rename)
            env.v3_ctx().declared_skip = None
            if not _is_ui_crossing(acquire_node, env.v3_ctx()):
                acquire = _journal_service_emit(acquire_node, env, acquire)
            compensations = _emit_compensations(step, env.compensated)
            if _is_ui_crossing(acquire_node, env.v3_ctx()):
                # issue #1369: a computer-use crossing registers its own
                # compensation, the site-spelled one or else the declared
                # one, even when it panics (`revl_ui_cross`)
                _emit_ui_crossing_step(env, method, step, index, acquire, compensations,
                                       body_locals, out, indent)
                continue
            out.append(f"{pad}let _ = {acquire};")
            if not compensations:
                continue
            # `compensation` (item 247 / the teardown-contract two-phase
            # abort): recover this activation's `RevlTeardown` through the
            # SAME fiber's `ctx` (`revl_teardown_of` reads the metadata
            # `revl_teardown_begin` stored there at activation), then register
            # a disposer that discharges on commit or queues onto phase 2 on
            # abort — never runs immediately, unlike the old placeholder.
            for compensate_node in compensations:
                undo_rename = _method_undo_rename(env, method)
                _method_undo_clones(env, method, out, indent)
                for local in sorted(_undo_reclone_locals(
                        acquire_node, compensate_node, body_locals, env.v3_ctx())):
                    out.append(f"{pad}let {local}_undo = {_ident(local, 'binding')}.clone();")
                    undo_rename[local] = f"{local}_undo"
                if not env.v3_ctx().ui_scope:
                    out.append(f"{pad}let _revl_teardown = revl_teardown_of(&self.ctx);")
                _emit_compensation_registration(
                    env, compensate_node, f"{env.name}.{method.get('name')}.compensate.{index}",
                    out, indent, undo_rename, ctx_expr="self.ctx", propagate=False)
        elif kind in ("let", "assign"):
            name = _ident(step.get("name"), "binding")
            # Seed the local's inferred type into the shared type table so a
            # later by-value use of it — a record field, a service-call/emit
            # argument (`emit sessions.append(id, Msg { content: answer })` then
            # `return answer`) — clones instead of moving it (E0382). Item 101
            # did this for the pure-fn path (`_v3_stmt`) but the effectful
            # provide-method renderer was missed, so a `let`-bound non-Copy local
            # reused after an emit/effect still moved (roadmap item 114).
            # `_by_value_arg` clones only a still-typed non-Copy identifier;
            # Copy scalars and fresh temporaries stay untouched, and over-cloning
            # a still-live immutable revl value is sound.
            inferred = _provide_let_type(env, step.get("value"), env.v3_ctx())
            if kind == "let":
                rename.pop(name, None)  # a local shadows an outer rename
            # issue #1723: `let key = k` must not MOVE the parameter `k`. A later
            # `effect ... undo` step clones every parameter into `<p>_undo`
            # (`_method_undo_clones`), and any later read of `k` would find it
            # moved (E0382). A bare parameter on the right is cloned; a body local
            # stays a move, since no undo clone reads it again.
            value_rename = rename
            param = _bare_param(step.get("value"), method)
            if param is not None:
                value_rename = dict(rename)
                value_rename[param] = f"{_ident(param, 'parameter')}.clone()"
            value = _expr(step["value"], env, value_rename)
            if kind == "let":
                out.append(f"{pad}let {'mut ' if step.get('mutable') else ''}"
                           f"{name} = {value};")
            else:
                out.append(f"{pad}{name} = {value};")
            if inferred is not None:
                env.v3_ctx().var_types[step.get("name")] = inferred
            if kind == "let" and step.get("name") is not None:
                body_locals.add(step.get("name"))
        elif kind == "let-effect":
            # item 397: the only let-effect admitted in a provide-method body is
            # a result-declared host CAS (`insert_if_absent`). Mirror the bare
            # `effect` bracket, but BIND the acquire's `bool` result and guard
            # the site-spelled undo on it — a `false` CAS's inverse is the
            # identity, so teardown never removes the winner's entry.
            if not _is_map_cas(step.get("acquire")):
                raise EmitError(
                    "let-effect not allowed inside a provide method "
                    "(Rust backend)")
            bind = _ident(step["bind"], "binding")
            undo_rename = _method_undo_rename(env, method)
            acquire_rename = dict(rename)
            for param in method.get("params") or []:
                acquire_rename[param] = f"{_ident(param, 'parameter')}.clone()"
            label = _string(f"{env.name}.{method.get('name')}.let-effect.{index}")
            undo_node = step.get("undo")
            acquire_node = step.get("acquire")
            _method_undo_clones(env, method, out, indent)
            for local in sorted(_undo_reclone_locals(
                    acquire_node, undo_node, body_locals, env.v3_ctx())):
                out.append(f"{pad}let {local}_undo = {_ident(local, 'binding')}.clone();")
                undo_rename[local] = f"{local}_undo"
            acquire = _expr(acquire_node, env, acquire_rename)
            jrn = _bracket_writes_host_map(step)
            if jrn:
                out.append(f"{pad}revl_journal_arm();")
            out.append(f"{pad}let {bind} = {acquire};")
            if jrn:
                out.append(f"{pad}revl_journal_disarm();")
            env.v3_ctx().var_types[step.get("bind")] = "Bool"
            body_locals.add(step.get("bind"))
            undo = _expr(undo_node, env, undo_rename)
            if jrn:
                out.append(
                    f"{pad}let _ = self.ctx.effect({label}, "
                    f"move || {{ if {bind} {{ revl_journal_arm(); {undo}; "
                    f"revl_journal_disarm(); }} Ok(()) }});"
                )
            else:
                out.append(
                    f"{pad}let _ = self.ctx.effect({label}, "
                    f"move || {{ if {bind} {{ {undo}; }} Ok(()) }});"
                )
        elif kind == "await":
            raise EmitError("await steps are not allowed inside method bodies (A1)")
        elif kind == "if" and _registers_under_control(step):
            # issue #3339: an `if` whose arm registers renders each arm through
            # this renderer, so a bracket registers where it executes. Rust
            # blocks are statements, so the arm keeps its own scope and an
            # untaken arm registers nothing.
            cond = _expr(step["cond"], env, rename)
            out.append(f"{pad}if {cond} {{")
            _method_body_lines(env, method, out, indent + 1,
                               step.get("then") or [], dict(rename),
                               set(body_locals), f"{index}.then.")
            if step.get("else"):
                out.append(f"{pad}}} else {{")
                _method_body_lines(env, method, out, indent + 1, step["else"],
                                   dict(rename), set(body_locals),
                                   f"{index}.else.")
            out.append(f"{pad}}}")
        elif kind in ("if", "while", "for", "break", "continue"):
            # issue #548: a top-level `if`/`while`/`for` may sit beside the
            # effect/emit steps of an effectful method (e.g. a guard that
            # `return`s early, then an `emit`). Its arms are pure, so the shared
            # pure renderer produces them; a Rust expression-block statement is
            # whitespace-insensitive, so the single-line form is valid at `pad`.
            for line in _rust_render_pure_stmts([step], env, dict(rename),
                                                method.get("name"),
                                                params=method.get("params") or ()):
                out.append(f"{pad}{line}")
        else:
            raise EmitError(f"unsupported method body step in Rust backend: {kind!r}")



def _emit_component_new(component: dict, services: dict, ir: dict | None = None) -> list[str]:
    """v2 components + effectful provide-method bodies.

    This is used for any component that needs more than the original v1 spike:
    `isolate`, `intercept`, or a provide method containing `effect`/`emit`.
    """
    ir = ir or {}
    env = _Env(
        component,
        services,
        types=ir.get("types"),
        functions=ir.get("functions"),
        externs=ir.get("externs"),
        components=ir.get("components"),
    )
    name = component["name"]
    cname = _ident(name, "component")
    isolate = component.get("isolate") or {}
    intercept = component.get("intercept") or {}
    has_effectful = _component_has_effectful_methods(
        component, _compensated_table(ir.get("externs") or []))

    for local, service in env.reqs.items():
        _req_ident(local, env)
        if service not in services:
            raise EmitError(f"requirement {local!r} names unknown service {service!r}")
    for key, service in env.provides.items():
        _ident(_host_key(key), "provision")
        if service not in services:
            raise EmitError(f"provision {key!r} names unknown service {service!r}")
    # `isolate`/`intercept` name the RAW wiring key, not the binding (issue #1914)
    for key in isolate:
        if key not in env.requires_raw and key not in env.provides_raw:
            raise EmitError(f"{name}: isolate key {key!r} is not declared")
    for key in intercept:
        if key not in env.requires_raw:
            raise EmitError(f"{name}: intercept key {key!r} is not a requirement")

    out: list[str] = []

    config_ty = _emit_config_struct(component, out)
    # FR-4: bind -> Rust value type for each host Map binding, so provider
    # struct fields and `Map::new()` carry a concrete `V` instead of leaving
    # `Map<_>` open.
    map_values = _component_map_values(env)

    for key, service in env.provides.items():
        # item 449 (G2): a routed provided key is realized by its router struct
        # (emitted below from `env.routes`), never by a hand-written provide
        # body — a body on the routed key is now refused at compile. So the
        # sanctioned router shape carries no `provide <key>` step, and emitting
        # a standalone provider struct here would produce an empty `impl <Svc>`
        # (no methods) that does not compile. Skip it; the router struct is the
        # provider. Mirrors the go tier, which only emits from body provide
        # steps and so never synthesized this struct.
        if key in env.routes:
            continue
        _ident(_host_key(key), "provision")
        struct = f"{cname}{_camel(_host_key(key))}"
        out.append(f"struct {struct} {{")
        for b in _binds(component):
            out.append(f"    {_ident(b, 'binding')}: {_bind_field_type(env, b, map_values)},")
        if env.reqs:
            for local, req_service in env.reqs.items():
                out.append(f"    {_req_ident(local, env)}: Arc<Box<dyn {_svc(req_service)}>>,")
        out.extend(_config_struct_field(component, key))
        if has_effectful:
            out.append("    ctx: Arc<cordis::Context>,")
        out.append("}")
        out.append(f"impl {_svc(service)} for {struct} {{")
        provide = next(
            (s for s in component.get("body") or []
             if s.get("step") == "provide" and s.get("name") == key),
            {"methods": []},
        )
        for method in provide.get("methods") or []:
            original_mname = method.get("name")
            mname = _method_ident(original_mname)
            params = ", ".join(
                f"{_ident(p, 'parameter')}: {_rust_type(_param_type(env, key, original_mname, p), env.types)}"
                for p in method.get("params") or []
            )
            ret = (_rust_type(_method_return(env, key, original_mname), env.types)
                   if _method_return(env, key, original_mname) else "()")
            # A provide-method body is rendered by the shared expression renderer, which
            # needs the parameter types to tell a string `+` from a numeric one.
            # Host Map bindings are registered too (as a `Map[...]` marker) so the
            # renderer knows their `get`/`remove` keys must be borrowed (FR-4).
            env.v3_ctx().var_types = {
                **{b: f"Map[{v}]" for b, v in map_values.items()},
                **{p: _param_type(env, key, original_mname, p)
                   for p in method.get("params") or []},
            }
            # item 421 F6: a parameter the service declared `Secret[T]` is a
            # declared DISCLOSURE RECEIVER; registering it at the head is what
            # lets every free-form sink scrub it once the body hands it on.
            secret_params = _secret_method_params(
                env, key, original_mname, method.get("params") or [])
            mark = "".join(_secret_mark_call(t, _ident(p, 'parameter'), tail=" ", types=env.types)
                           for p, t in secret_params)
            if has_effectful:
                env.v3_ctx().declared_ctx = "self.ctx"
                env.v3_ctx().declared_label = f"{env.name}.{original_mname}.declared.compensate"
            scope = _ui_method_scope(env, key, original_mname)
            if scope is not None:
                out.append(f"    fn {mname}(&self, {params}) -> {ret} {{")
                if secret_params:
                    out.append(f"        {mark.rstrip()}")
                _ui_scoped_method_body(env, method, scope, ret, out)
                out.append("    }")
            elif _method_has_effectful_steps(method):
                out.append(f"    fn {mname}(&self, {params}) -> {ret} {{")
                if secret_params:
                    out.append(f"        {mark.rstrip()}")
                _method_body_lines(env, method, out, indent=2)
                out.append("    }")
            else:
                out.append(f"    fn {mname}(&self, {params}) -> {ret} {{ {mark}{_method_body_pure_new(env, method)} }}")
            env.v3_ctx().declared_ctx = None
        out.append("}")
        out.append("")


    if intercept:
        inject_parts = []
        for local in env.reqs:
            raw = env.req_keys.get(local, local)
            if raw in intercept:
                base = f"{cname}{_camel(_host_key(raw))}"
                defs: list[str] = []
                type_names: dict = {}
                counter = [0]
                # called for its side effect: it appends the generated struct
                # defs to `defs` (emitted below). Its return type string is not
                # needed here, only the literal from `_intercept_json_lit`.
                _intercept_json_type(intercept[raw], base, defs, type_names, counter)
                meta_lit = _intercept_json_lit(intercept[raw], base, defs, type_names, counter)
                out.extend(defs)
                inject_parts.append(f".require_with({_string(raw)}, {meta_lit})")
            else:
                inject_parts.append(f".require({_string(raw)})")
        inject = "Inject::none()" + "".join(inject_parts)
    else:
        inject = _rust_inject(env)

    # item 167: a per-(component, key) router struct for each routed require.
    for key in env.routes:
        out.extend(_emit_router_struct(env, cname, key, env.requires_raw[key], env.routes[key]))

    uses_await = _component_uses_await(component)
    plugin_fn = "cordis::plugin_async::<{0}, _, _>" if uses_await else "cordis::plugin_sync::<{0}, _>"
    closure = "        |ctx, config| async move {" if uses_await else "        |ctx, config| {"
    out.append(f"pub fn {_snake_fn(name)}() -> cordis::PluginHandle {{")
    if _RECORD_SINK:
        # issue #2345: open the WAL (and make its header durable) when the
        # component is built, before activation, so a log that cannot be
        # written stops the run before the first host call, not after it.
        out.append("    revl_wal_sink();")
    out.append(f"    {plugin_fn.format(config_ty)}(")
    out.append(f"        {_string(name)},")
    out.append(f"        cordis::{inject},")
    out.append(closure)
    if env.needs_teardown:
        _emit_teardown_begin(env, out, indent=3)
    out.extend(_emit_config_application(component, config_ty, indent=3))
    # item 421 F6: a `Secret[T]` config field is registered at load, right after
    # config is applied and before any effect can quote it. The value arrives
    # once, through this closure (the go tier registers at `Load<Comp>`).
    out.extend(_secret_config_mark(component.get("config") or [], indent=3,
                                   types=env.types))
    out.extend(_emit_provide_config_local(component, indent=3))
    # Realm isolation is NOT applied here. cordis evaluates a plugin's reactive
    # `Inject` gate against the context the plugin is registered on, before this
    # closure ever runs — so isolating `ctx` inside the body cannot scope the
    # gate, and an isolated `requires kv in realm("t")` would hang Pending
    # forever (the fiber's `meta.isolates` never carries the realm). Isolation
    # is instead applied at plug time via `_revl_isolate_ctx` below, mirroring
    # the python/typescript backends' `plug()` helper. `ctx` is therefore
    # already the isolated context here, so provides/requires resolve in-realm.
    _emit_req_bindings(env, cname, out, indent=3)
    for step in component.get("body") or []:
        if step.get("step") == "provide":
            key = step.get("name")
            service = step.get("service")
            pkey = _provide_local(key)
            struct = f"{env.name}{_camel(_host_key(key))}"
            fields = ", ".join(
                [f"{_ident(b, 'binding')}: {_ident(b, 'binding')}.clone()" for b in _binds(env.component)]
                + [f"{_req_ident(local, env)}: {_req_ident(local, env)}.clone()"
                   for local in env.reqs]
                + _config_ctor_field(env.component, key)
                + (["ctx: Arc::new(ctx.clone())"] if has_effectful else [])
            )
            out.append(f"            let {pkey}_box: Box<dyn {_svc(service)}> = Box::new({struct} {{ {fields} }});")
            out.append(f"            ctx.provide({_string(key)}, {pkey}_box)?;")
        else:
            _emit_step(step, env, out, indent=3)
    if env.needs_teardown:
        _emit_teardown_commit(env, out, indent=3)
    out.append("            Ok(cordis::PluginOutput::none())")
    out.append("        },")
    out.append("    )")
    out.append("}")
    out.append("")
    return out


def _emit_component_auto(component: dict, services: dict, ir: dict | None = None) -> list[str]:
    if (
        not (component.get("isolate") or component.get("intercept"))
        and not _component_has_effectful_methods(
            component, _compensated_table((ir or {}).get("externs") or []))
    ):
        return _emit_component(component, services, ir)
    return _emit_component_new(component, services, ir)


def _collect_realm_labels(components: list) -> list[tuple[str, str]]:
    """Every distinct ``(realm, key)`` pair the program isolates on, sorted.

    Keyed by the PAIR, not the realm string alone (issue #2014). cordis-rs keys
    its provision store by ``Isolation`` alone, so one Isolation per realm
    *string* put ``isolate db in realm("wa")`` and ``isolate api in
    realm("wa")`` in one slot: the second provider failed with
    ``DuplicateService`` and resolving ``api`` returned the ``db`` provider —
    the same authority confusion #1543 fixed for the py/ts tiers (#1549).

    Sorting by the ``realm/key`` encoding (keys are identifiers, so the encoding
    is injective and the last ``/`` recovers the split) makes index assignment a
    pure function of the pair *set*, so the same source lowers to the same
    Isolation values on every build.
    """
    pairs: set[tuple[str, str]] = set()
    for component in components:
        for key, realm in (component.get("isolate") or {}).items():
            pairs.add((realm, key))
        # item 167: a router resolves its worker realms by label too; every such
        # realm has a provider (G2, verified at link time) so it is normally
        # already collected, but register it explicitly to be robust.
        for key, route in (component.get("routes") or {}).items():
            for realm in route.get("realms") or []:
                pairs.add((realm, key))
    return sorted(pairs, key=lambda pair: f"{pair[0]}/{pair[1]}")


def _revl_realm_helper(components: list) -> list[str]:
    """Lower each distinct realm label to a STABLE, DETERMINISTIC Isolation
    from a reserved high region of the u64 scope space.

    cordis-rs mints framework scope labels from a monotonic counter that
    starts at 1 and increments by 1 (`RootInner::scope`,
    cordis-rs-0.3.0/src/context.rs:86-88), so every framework label lands in
    the low range [1, 2^63). We tag realm labels with the top bit set, which
    that counter cannot reach without 2^63 allocations — provably disjoint
    from framework labels (the collision `Isolation::from_raw`'s own docs
    warn about, context.rs:20-25). Distinct `(realm, key)` pairs get distinct
    indices, so an equal pair shares a slot (a component resolving a sibling's
    provision in the same realm) and no two pairs ever collide. Unlike the
    former `DefaultHasher`, this registry is fixed build-to-build and depends
    on no std hashing internals.
    """
    labels = _collect_realm_labels(components)
    lines = [
        "pub fn _revl_realm(realm: &str, key: &str) -> cordis::Isolation {",
        "    // Top bit reserved for realm labels: disjoint from cordis-rs's",
        "    // monotonic scope counter (starts at 1, +1 each isolate()).",
        "    const REVL_REALM_TAG: u64 = 0x8000_0000_0000_0000;",
        "    let index: u64 = match (realm, key) {",
    ]
    for i, (realm, key) in enumerate(labels):
        lines.append(f"        ({_string(realm)}, {_string(key)}) => {i},")
    lines.append(
        '        other => panic!("revl: realm label {other:?} missing from '
        'compile-time registry"),'
    )
    lines.extend(
        [
            "    };",
            "    cordis::Isolation::from_raw(REVL_REALM_TAG | index)",
            "}",
            "",
        ]
    )
    return lines



def _emit_router_struct(env: "_Env", cname: str, key: str, service: str,
                        route: dict) -> list[str]:
    """item 167: the emitted realization of a routed require (item 162's
    `routes` IR) on cordis-rs, mirroring src/revl/run.py::_Router.

    A per-(component, key) struct implementing the required service trait. It
    holds no worker handle — every trait call re-resolves the live per-realm
    handle off the same strict, realm-scoped committed-view read a normal
    require uses (`ctx.root().isolate_with(k, realm(w)).get::<Box<dyn S>>(k)`,
    which cordis-rs returns `Ok(None)` for a non-ACTIVE provider). So a
    withdrawn worker drops out of the live set and its calls go to the
    survivors — reactive failover from the emitted body. The struct is wrapped
    as the component's `Arc<Box<dyn S>>` handle, so a provide-method's
    `<key>.<op>(…)` forwards straight through it (G2: one provider downstream).
    """
    struct = f"RevlRouter{cname}{_camel(_host_key(key))}"
    boxed = f"std::sync::Arc<Box<dyn {_svc(service)}>>"
    realms = list(route.get("realms") or [])
    strategy = route.get("strategy") or "round_robin"
    realm_lits = ", ".join(f"{_string(r)}.to_string()" for r in realms)
    methods = (env.services.get(service) or {}).get("methods") or {}

    out: list[str] = [
        f"struct {struct} {{",
        "    ctx: cordis::Context,",
        "    key: String,",
        "    realms: Vec<String>,",
        "    strategy: String,",
        "    cursor: std::sync::Mutex<usize>,",
        "    served: std::sync::Mutex<std::collections::HashMap<String, u64>>,",
        "}",
        f"impl {struct} {{",
        f"    fn _revl_new(ctx: cordis::Context) -> {boxed} {{",
        "        std::sync::Arc::new(Box::new(Self {",
        "            ctx: ctx.root(),",
        f"            key: {_string(key)}.to_string(),",
        f"            realms: vec![{realm_lits}],",
        f"            strategy: {_string(strategy)}.to_string(),",
        "            cursor: std::sync::Mutex::new(0),",
        "            served: std::sync::Mutex::new(std::collections::HashMap::new()),",
        "        }))",
        "    }",
        f"    fn _revl_live(&self) -> Vec<(String, {boxed})> {{",
        "        let mut out = Vec::new();",
        "        for realm in &self.realms {",
        "            let scoped = self.ctx.isolate_with("
        "self.key.as_str(), _revl_realm(realm.as_str(), self.key.as_str()));",
        f"            if let Ok(Some(handle)) = scoped.get::<Box<dyn {_svc(service)}>>"
        "(self.key.as_str()) {",
        "                out.push((realm.clone(), handle));",
        "            }",
        "        }",
        "        out",
        "    }",
        f"    fn _revl_select(&self) -> {boxed} {{",
        "        let live = self._revl_live();",
        "        if live.is_empty() {",
        "            panic!(\"revl: router for {:?} has no live worker: all {} "
        "realm(s) ({}) have withdrawn\", self.key, self.realms.len(), "
        "self.realms.join(\", \"));",
        "        }",
        "        if self.strategy == \"least_loaded\" {",
        "            let served = self.served.lock().unwrap();",
        "            let mut best: usize = 0;",
        "            for i in 1..live.len() {",
        "                let ci = *served.get(&live[i].0).unwrap_or(&0);",
        "                let cb = *served.get(&live[best].0).unwrap_or(&0);",
        "                if ci < cb { best = i; }",
        "            }",
        "            drop(served);",
        "            let realm = live[best].0.clone();",
        "            *self.served.lock().unwrap().entry(realm).or_insert(0) += 1;",
        "            live[best].1.clone()",
        "        } else {",
        "            let n = self.realms.len();",
        "            let mut cursor = self.cursor.lock().unwrap();",
        "            let start = *cursor;",
        "            for off in 0..n {",
        "                let cand = &self.realms[(start + off) % n];",
        "                if let Some((realm, handle)) = live.iter().find(|(r, _)| r == cand) {",
        "                    *cursor = (start + off + 1) % n;",
        "                    drop(cursor);",
        "                    *self.served.lock().unwrap().entry(realm.clone())"
        ".or_insert(0) += 1;",
        "                    return handle.clone();",
        "                }",
        "            }",
        "            unreachable!()",
        "        }",
        "    }",
        "}",
        f"impl {_svc(service)} for {struct} {{",
    ]
    for mname, method in methods.items():
        rmname = _method_ident(mname)
        params = ", ".join(
            f"{_ident(p.get('name'), 'parameter')}: {_rust_type(p.get('type'), env.types)}"
            for p in method.get("params") or []
        )
        args = ", ".join(_ident(p.get("name"), "parameter")
                         for p in method.get("params") or [])
        ret = _rust_type(method.get("returns"), env.types) if method.get("returns") else "()"
        out.append(f"    fn {rmname}(&self, {params}) -> {ret} {{ "
                   f"self._revl_select().{rmname}({args}) }}")
    out.append("}")
    out.append("")
    return out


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


def _emit_component(component: dict, services: dict, ir: dict | None = None) -> list[str]:
    ir = ir or {}
    _refuse_required_stream(component, "cordis-rs")
    env = _Env(
        component,
        services,
        types=ir.get("types"),
        functions=ir.get("functions"),
        externs=ir.get("externs"),
        components=ir.get("components"),
    )
    name = component["name"]
    cname = _ident(name, "component")
    out: list[str] = []

    config_ty = _emit_config_struct(component, out)
    # FR-4: bind -> Rust value type for each host Map binding, so provider
    # struct fields and `Map::new()` carry a concrete `V` instead of leaving
    # `Map<_>` open.
    map_values = _component_map_values(env)

    for key, service in env.provides.items():
        # item 449 (G2): a routed provided key is realized by its router struct
        # (emitted below from `env.routes`), never a hand-written provide body,
        # which is now refused at compile. Emitting a standalone provider struct
        # here would yield an empty `impl <Svc>` that does not compile; skip it.
        if key in env.routes:
            continue
        _ident(_host_key(key), "provision")
        struct = f"{cname}{_camel(_host_key(key))}"
        out.append(f"struct {struct} {{")
        for b in _binds(component):
            out.append(f"    {_ident(b, 'binding')}: {_bind_field_type(env, b, map_values)},")
        # a provide-method may call a required service, so the provider owns
        # the same bindings the effectful path captures (java does this too)
        for local, req_service in env.reqs.items():
            out.append(f"    {_req_ident(local, env)}: Arc<Box<dyn {_svc(req_service)}>>,")
        out.extend(_config_struct_field(component, key))
        out.append("}")
        out.append(f"impl {_svc(service)} for {struct} {{")
        provide = next(
            (s for s in component.get("body") or []
             if s.get("step") == "provide" and s.get("name") == key),
            {"methods": []},
        )
        for method in provide.get("methods") or []:
            # issue #1512: the service table is keyed by the revl name; the
            # Rust spelling is for the `fn` alone.
            mname = method.get("name")
            params = ", ".join(
                f"{_ident(p, 'parameter')}: {_rust_type(_param_type(env, key, mname, p), env.types)}"
                for p in method.get("params") or []
            )
            ret = (_rust_type(_method_return(env, key, mname), env.types)
                   if _method_return(env, key, mname) else "()")
            # A provide-method body is rendered by the shared expression renderer, which
            # needs the parameter types to tell a string `+` from a numeric one.
            # Host Map bindings are registered too (as a `Map[...]` marker) so the
            # renderer knows their `get`/`remove` keys must be borrowed (FR-4).
            env.v3_ctx().var_types = {
                **{b: f"Map[{v}]" for b, v in map_values.items()},
                **{p: _param_type(env, key, mname, p)
                   for p in method.get("params") or []},
            }
            # item 421 F6: register a `Secret[T]` provide-method parameter (the
            # declared receiver) at the method head, so a body that hands it on
            # to a free-form sink is scrubbed.
            secret_params = _secret_method_params(
                env, key, mname, method.get("params") or [])
            mark = "".join(_secret_mark_call(t, _ident(p, 'parameter'), tail=" ", types=env.types)
                           for p, t in secret_params)
            out.append(f"    fn {_method_ident(mname)}(&self, {params}) -> {ret} {{ {mark}{_method_body(env, method)} }}")
        out.append("}")
        out.append("")

    # item 167: a per-(component, key) router struct for each routed require.
    for key in env.routes:
        out.extend(_emit_router_struct(env, cname, key, env.requires_raw[key], env.routes[key]))

    inject = _rust_inject(env)
    uses_await = _component_uses_await(component)
    plugin_fn = "cordis::plugin_async::<{0}, _, _>" if uses_await else "cordis::plugin_sync::<{0}, _>"
    closure = "        |ctx, config| async move {" if uses_await else "        |ctx, config| {"
    out.append(f"pub fn {_snake_fn(name)}() -> cordis::PluginHandle {{")
    if _RECORD_SINK:
        # issue #2345: open the WAL (and make its header durable) when the
        # component is built, before activation, so a log that cannot be
        # written stops the run before the first host call, not after it.
        out.append("    revl_wal_sink();")
    out.append(f"    {plugin_fn.format(config_ty)}(")
    out.append(f"        {_string(name)},")
    out.append(f"        cordis::{inject},")
    out.append(closure)
    if env.needs_teardown:
        _emit_teardown_begin(env, out, indent=3)
    out.extend(_emit_config_application(component, config_ty, indent=3))
    # item 421 F6: a `Secret[T]` config field is registered at load, right after
    # config is applied and before any effect can quote it. The value arrives
    # once, through this closure (the go tier registers at `Load<Comp>`).
    out.extend(_secret_config_mark(component.get("config") or [], indent=3,
                                   types=env.types))
    out.extend(_emit_provide_config_local(component, indent=3))
    _emit_req_bindings(env, cname, out, indent=3)
    for step in component.get("body") or []:
        _emit_step(step, env, out, indent=3)
    if env.needs_teardown:
        _emit_teardown_commit(env, out, indent=3)
    out.append("            Ok(cordis::PluginOutput::none())")
    out.append("        },")
    out.append("    )")
    out.append("}")
    out.append("")
    return out


def _rust_inject(env: "_Env") -> str:
    """The `Inject` gate. item 167: routed keys never enter the gate — they have
    no single-realm provider (the workers live in the named realms), so a fiber
    waiting on one would hang Pending forever; the router resolves them per call."""
    gated = [env.req_keys.get(k, k) for k in env.reqs if k not in env.route_of]
    return "Inject::none()" if not gated else f"Inject::new({_string(gated)})"


def _emit_teardown_begin(env: "_Env", out: list[str], indent: int) -> None:
    """item 243 Slice 2b: open this activation's `RevlTeardown` FIRST (before
    any user step registers an effect), so the phase-2 drain hook it
    registers is disposed LAST by cordis-rs's LIFO unload — see
    `_revl_teardown_preamble`. `ctx` is rebound to the extended context
    `revl_teardown_begin` returns, so every later use of `ctx` in this
    activation (provide-struct construction included) carries the teardown
    state a provide-method later recovers via `revl_teardown_of`."""
    pad = "    " * indent
    label = _string(env.name + ".teardown.phase2")
    out.append(f"{pad}let (ctx, _revl_teardown) = revl_teardown_begin(&ctx, {label})?;")


def _emit_teardown_commit(env: "_Env", out: list[str], indent: int) -> None:
    """The abort-vs-commit discriminator: flip `committed` right before this
    activation reports success, mirroring `Frame.drain` on py — every
    transactional/compensation disposer collected so far discharges (rather
    than replaying) from this instant on, whenever cordis-rs eventually
    disposes this fiber for real."""
    pad = "    " * indent
    out.append(
        f"{pad}_revl_teardown.committed.store(true, std::sync::atomic::Ordering::Release);"
    )


def _emit_req_bindings(env: "_Env", cname: str, out: list[str], indent: int) -> None:
    """Bind each required service in the plugin closure. A routed key (item 167)
    binds a router struct that re-resolves live workers per call; a plain
    require binds the single active provider through the Inject gate."""
    pad = "    " * indent
    for local, service in env.reqs.items():
        raw = env.req_keys.get(local, local)
        if local in env.route_of:
            struct = f"RevlRouter{cname}{_camel(_host_key(raw))}"
            out.append(f"{pad}let {_req_ident(local, env)}: std::sync::Arc<Box<dyn {_svc(service)}>> = "
                       f"{struct}::_revl_new(ctx.clone());")
        else:
            out.append(f"{pad}let {_req_ident(local, env)} = ctx.require::<Box<dyn {_svc(service)}>>({_string(raw)})?;")


def _emit_setup_value(node: dict, env: _Env) -> str:
    """Lower a setup value.

    revl `Str` is emitted as `String`, and `_render_expr` already lowers every
    string literal to an owned `String::from(..)`, so a setup `let` binding
    never risks being inferred as `&str` and needs no extra coercion here.
    """
    return _expr(node, env)


def _emit_setup_step(step: dict, env: _Env, out: list[str], indent: int) -> None:
    """Lower a pure block-effect setup step (stratum-1)."""
    pad = "    " * indent
    kind = step.get("step")
    if kind == "let":
        name = _ident(step.get("name"), "setup binding")
        out.append(f"{pad}let mut {name} = {_emit_setup_value(step.get('value'), env)};")
    elif kind == "assign":
        name = _ident(step.get("name"), "setup assign")
        out.append(f"{pad}{name} = {_emit_setup_value(step.get('value'), env)};")
    elif kind == "expr":
        out.append(f"{pad}let _ = {_expr(step.get('expr'), env)};")
    elif kind == "if":
        out.append(f"{pad}if {_expr(step.get('cond'), env)} {{")
        for nested in step.get("then") or []:
            _emit_setup_step(nested, env, out, indent + 1)
        if step.get("else"):
            out.append(f"{pad}}} else {{")
            for nested in step.get("else") or []:
                _emit_setup_step(nested, env, out, indent + 1)
        out.append(f"{pad}}}")
    elif kind == "assert":
        out.append(f"{pad}assert!({_expr(step.get('expr'), env)});")
    else:
        raise EmitError(f"unsupported setup step in Rust backend: {kind!r}")


def _emit_witnessed_step(env: "_Env", step: dict, ext: dict, out: list[str],
                         indent: int, bind: str | None) -> None:
    """Emit a witnessed effect (item 243): run the mutation, and on `Ok`
    register the extern's DECLARED inverse as a `transactional` entry in the
    activation's `RevlTeardown` (docs/design/teardown-contract.md). Mirrors
    backends/python/emit.py's `_witnessed_step`: unlike a bracket (a plain
    `ctx.effect` that always replays), this disposer reads `committed` at
    DISPOSAL time — discharge (drop the witness, do nothing) on a clean
    commit, replay the declared inverse on abort. Registration is
    unconditional over the `Ok` branch; an `Err` mutation touched nothing, so
    it registers no rollback (243 rule: Ok-conditional). `bind`, when given,
    holds the WHOLE `Result` (not unwrapped) — same as py's `_witnessed_step`."""
    pad = "    " * indent
    n = env.wit_counter
    env.wit_counter += 1
    tmp = f"_revl_wit{n}"
    witv = f"_revl_witv{n}"
    out.append(f"{pad}let {tmp} = {_expr(step.get('acquire'), env)};")
    witness_ty = _rust_type(ext.get("witness"), env.types)
    label = _string(env.name + "." + (step.get("bind") or "effect") + ".witnessed")
    out.append(f"{pad}if let Ok(ref {witv}) = {tmp} {{")
    out.append(f"{pad}    let result: {witness_ty} = {witv}.clone();")
    if _RECORD_MODE:
        # item 322 Slice 2: the durable exit. At REGISTRATION (this branch runs
        # during activation, when the mutation happened) write the
        # discharge-descriptor — the re-issuable named call recover replays LIFO
        # to undo the mutation — and fsync it, so a crash BEFORE commit is still
        # recoverable from the log alone. `result` (the Ok witness) is
        # stringified as the referent argument; the borrow ends before `result`
        # moves into the disposer closure below. Mirrors the go tier's
        # `revlRecordTransactional` call at the same point.
        undo_callee = (ext.get("undo") or {}).get("callee") or {}
        undo_name = str(undo_callee.get("name") or undo_callee.get("id") or "undo")
        # ...unless the author declared the witness position confidential
        # (`Result[Secret[W], E]`, the shape a fallible lease has to use), in
        # which case the descriptor carries the placeholder instead: the WAL is
        # a plaintext file at rest, and a `Secret[T]` declaration authorises
        # disclosure to the declared receiver, never a durable copy. The stamp
        # is the compiler's (`secret_witness`), so the decision is made once,
        # here, at the point that writes the record — never at each reader.
        referent = (f'{_string(_REDACTED_SECRET)}.to_string()'
                    if ext.get("secret_witness") else 'format!("{}", result)')
        out.append(
            f'{pad}    revl_record_transactional({_string(ext.get("name"))}, '
            f'{_string(undo_name)}, vec![{referent}]);')
    out.append(f"{pad}    let _revl_state = _revl_teardown.clone();")
    undo = _expr(ext["undo"], env)
    out.append(f"{pad}    ctx.effect({label}, move || {{")
    out.append(f"{pad}        if !_revl_state.committed.load(std::sync::atomic::Ordering::Acquire) {{")
    out.append(f"{pad}            let _ = {undo};")
    out.append(f"{pad}        }}")
    out.append(f"{pad}        Ok(())")
    out.append(f"{pad}    }})?;")
    out.append(f"{pad}}}")
    if bind is not None:
        out.append(f"{pad}let {bind} = {tmp};")


def _emit_method_witnessed_step(env: "_Env", method: dict, step: dict, ext: dict,
                                out: list[str], indent: int) -> None:
    """Emit a witnessed effect inside a PROVIDE-METHOD body — item 324, THE
    per-tool-call H1 gate (docs/design/243-witnessed-externs.md,
    docs/design/teardown-contract.md). Mirrors backends/python/emit.py's
    `_method_witnessed_step` / `Frame.transactional_method`: run the per-call
    mutation, and on `Ok` register the extern's DECLARED inverse as a
    `transactional` entry on the ENCLOSING COMPONENT's activation frame,
    recovered through `self.ctx` (the SAME fiber `revl_teardown_begin` extended
    at activation — `revl_teardown_of` reads the metadata stored there). The
    method returns, but the inverse must outlive the call: it survives on the
    component-long activation frame until the component/session commits or
    aborts.

    THE SOUNDNESS HAZARD, and why rust does NOT have it. On cordis-py the
    obvious "adopt the entry as a sibling effect" is unsound: py flips
    `_committed` LAZILY, inside `Frame.drain` at teardown, and cordis-py
    disposes an adopted sibling effect BEFORE that drain — so on a clean unload
    the disposer would observe `_committed` still False and wrongly revert the
    deliverable. py's fix PARKS the entry (`_deferred_transactional`) for `drain`
    to dispose after the commit bit is settled. The rust tier flips `committed`
    EAGERLY, at activation-end (`_emit_teardown_commit`, the same instant py's
    drain would). By the time a per-tool-call method runs and registers this
    sibling `self.ctx.effect` disposer, `committed` is ALREADY settled (True on
    a live activation), and cordis-rs disposes it in the fiber's single LIFO
    unload pass where it reads that settled bit by construction — discharge
    (drop the witness, do nothing) on a clean commit, replay the declared
    inverse on abort (`revl_abort` cleared `committed` before unload). No
    park-for-drain discipline is needed: eager commit sidesteps the premature-
    disposal window entirely. Registration is fire-and-forget (`let _ =
    self.ctx.effect(...)`) — a non-`Result` method signature cannot `?`-propagate
    — matching every other method-body registration, and unconditional over the
    `Ok` branch (an `Err` mutation touched nothing, so it schedules no
    rollback: 243's Ok-conditional rule)."""
    pad = "    " * indent
    n = env.wit_counter
    env.wit_counter += 1
    tmp = f"_revl_wit{n}"
    witv = f"_revl_witv{n}"
    # The shared expression renderer already clones a typed non-Copy param used
    # by value as a call argument (`_by_value_arg`), so the acquire needs only
    # the component-scope rename — no extra param `.clone()` (that would double).
    out.append(f"{pad}let {tmp} = {_expr(step.get('acquire'), env, _method_scope_rename(env))};")
    witness_ty = _rust_type(ext.get("witness"), env.types)
    label = _string(f"{env.name}.{method.get('name')}.witnessed")
    undo = _expr(ext["undo"], env)
    out.append(f"{pad}if let Ok(ref {witv}) = {tmp} {{")
    out.append(f"{pad}    let result: {witness_ty} = {witv}.clone();")
    if env.v3_ctx().ui_scope:
        # issue #1369: inside a UI scope the inverse is the scope's until the
        # call returns
        undo_node = ext["undo"]
        out.append(f"{pad}    {env.v3_ctx().ui_scope}.witnessed({label}, "
                   f"{_string(_comp_name(_as_fn_call(undo_node)))}, "
                   f"Box::new(move || {{ let _ = {undo}; }}));")
        out.append(f"{pad}}}")
        return
    out.append(f"{pad}    let _revl_state = revl_teardown_of(&self.ctx);")
    out.append(f"{pad}    let _ = self.ctx.effect({label}, move || {{")
    out.append(f"{pad}        if !_revl_state.committed.load(std::sync::atomic::Ordering::Acquire) {{")
    out.append(f"{pad}            let _ = {undo};")
    out.append(f"{pad}        }}")
    out.append(f"{pad}        Ok(())")
    out.append(f"{pad}    }});")
    out.append(f"{pad}}}")


def _emit_ui_crossing_step(env: "_Env", method: dict, step: dict, index: int, acquire: str,
                           compensations: list, body_locals: set, out: list[str],
                           indent: int) -> None:
    """An `emit` statement whose call is a computer-use crossing inside a UI
    scope (issue #1369). One compensation per crossing (issue #1902): the
    site-spelled clause, else the extern's declared one. The locals the
    compensation reads are cloned first, as on the plain path, so its `move`
    closure owns them."""
    pad = "    " * indent
    comp = "None"
    if compensations:
        compensate_node = compensations[0]
        undo_rename = _method_undo_rename(env, method)
        _method_undo_clones(env, method, out, indent)
        for local in sorted(_undo_reclone_locals(
                step.get("expr"), compensate_node, body_locals, env.v3_ctx())):
            out.append(f"{pad}let {local}_undo = {_ident(local, 'binding')}.clone();")
            undo_rename[local] = f"{local}_undo"
        # issue #2373: a compensation through a service `emission` method is
        # journalled, as at every other compensation site
        call = _journal_service_comp(compensate_node, env,
                                     _expr(compensate_node, env, rename=undo_rename))
        comp = _ui_comp(f"{env.name}.{method.get('name')}.compensate.{index}",
                        compensate_node, call)
    out.append(f"{pad}let _ = {_ui_cross(env.v3_ctx(), step.get('expr'), acquire, comp)};")


def _emit_compensation_registration(env: "_Env", compensate_node: dict, label_text: str,
                                    out: list[str], indent: int, rename: dict[str, str],
                                    ctx_expr: str = "ctx", propagate: bool = True) -> None:
    """The shared tail of a `compensation` entry registration (item 247, the
    teardown-contract two-phase abort): wrap the (already-renamed) compensate
    call in a boxed `FnOnce`, and register a disposer that discharges on
    commit or QUEUES onto the activation's phase-2 queue on abort, instead of
    running immediately — see `_revl_teardown_preamble` for why that queueing
    is what gives Phase 1 (bracket + transactional) priority over Phase 2
    (compensation) for free, from cordis-rs's own LIFO dispose order.

    `ctx_expr` is `"ctx"` (`?`-propagated, `propagate=True`) at activation
    level and `"self.ctx"` (fire-and-forget, `propagate=False`, matching every
    other method-body registration) inside a provide method."""
    pad = "    " * indent
    call = _journal_service_comp(compensate_node, env,
                                 _expr(compensate_node, env, rename=rename))
    if env.v3_ctx().ui_scope:
        # issue #1369: inside a UI scope the entry is the scope's until the
        # call returns
        out.append(f"{pad}{env.v3_ctx().ui_scope}.register(\"\", "
                   f"{_ui_comp(label_text, compensate_node, call)});")
        return
    label = _string(label_text)
    tail = "?;" if propagate else ";"
    lead = "" if propagate else "let _ = "
    out.append(f"{pad}let _revl_state = _revl_teardown.clone();")
    out.append(f"{pad}let _revl_call: Box<dyn FnOnce() + Send> = Box::new(move || {{ let _ = {call}; }});")
    out.append(f"{pad}{lead}{ctx_expr}.effect({label}, move || {{")
    out.append(f"{pad}    if !_revl_state.committed.load(std::sync::atomic::Ordering::Acquire) {{")
    out.append(f"{pad}        _revl_state.phase2.lock().unwrap().push(")
    out.append(f"{pad}            RevlPendingCompensation {{ label: {label}.to_string(), call: _revl_call }});")
    out.append(f"{pad}    }}")
    out.append(f"{pad}    Ok(())")
    out.append(f"{pad}}}){tail}")


def _emit_activation_compensation(env: "_Env", compensate_node: dict, out: list[str],
                                  indent: int) -> None:
    """`emit ... compensate` at activation level. Requires `env.needs_teardown`
    (the caller guarantees `_revl_teardown`/`ctx` are the extended locals from
    `_emit_teardown_begin`). Pre-clones every `req` and every prior
    activation-body `let-effect` bind the compensate expression reads, so the
    `move` closure owns copies the forward `emit` call cannot have moved out
    from under it (mirrors the existing bracket-undo req cloning above)."""
    pad = "    " * indent
    referenced: set[str] = set()
    _expr_var_names(compensate_node, referenced)
    rename: dict[str, str] = {}
    for req in env.reqs:
        req_c = f"{req}_comp"
        out.append(f"{pad}let {req_c} = {_req_ident(req, env)}.clone();")
        rename[req] = req_c
    for local in sorted(referenced & set(env.activation_binds)):
        local_c = f"{local}_comp"
        out.append(f"{pad}let {local_c} = {_ident(local, 'binding')}.clone();")
        rename[local] = local_c
    _emit_compensation_registration(
        env, compensate_node, env.name + ".compensate", out, indent, rename)


def _emit_step(step: dict, env: _Env, out: list[str], indent: int) -> None:
    pad = "    " * indent
    kind = step.get("step")
    if kind == "let-effect":
        for setup in step.get("setup") or []:
            _emit_setup_step(setup, env, out, indent)
        wit = _witnessed_extern_for(env, step.get("acquire"))
        if wit is not None:
            _emit_witnessed_step(env, step, wit, out, indent, bind=_ident(step["bind"], "binding"))
            env.activation_binds.append(step["bind"])
            return
        bind = _ident(step["bind"], "binding")
        env.activation_binds.append(step["bind"])
        acquire = _expr(step["acquire"], env)
        # FR-4: pin the host Map's value type at the constructor so rustc
        # never has to infer it — a binding no provider struct captures, or
        # one whose only typed use is a `get`, would leave `Map<V>` open.
        acq = step.get("acquire") or {}
        if acq.get("kind") == "host" and acq.get("fn") == "Map.new":
            v = _component_map_values(env).get(step["bind"], "String")
            acquire = f"Map::<{v}>::new()"
        jrn = _bracket_writes_host_map(step)
        if jrn:
            out.append(f"{pad}revl_journal_arm();")
        if _held_bind_type(env, step["bind"]) is not None:
            out.append(f"{pad}let {bind} = {acquire};")
        else:
            out.append(f"{pad}let {bind} = Arc::new({acquire});")
        if jrn:
            out.append(f"{pad}revl_journal_disarm();")
        undo_name = f"{bind}_undo"
        out.append(f"{pad}let {undo_name} = {bind}.clone();")
        undo_rename = {step["bind"]: undo_name}
        for req in env.reqs:
            req_undo = f"{req}_undo"
            out.append(f"{pad}let {req_undo} = {_req_ident(req, env)}.clone();")
            undo_rename[req] = req_undo
        is_cas = _is_map_cas(step.get("acquire"))
        if is_cas:
            # item 397: a result-declared host CAS binds an `Arc<bool>`. Its
            # site-spelled undo removes from a PRIOR activation bind (the
            # ledger); a bare `move` closure would consume that bind, leaving
            # the later provide struct's `.clone()` a use-after-move (E0382).
            # Reclone every referenced prior activation bind into the closure,
            # exactly as the reqs are recloned above.
            referenced: set[str] = set()
            _expr_var_names(step.get("undo"), referenced)
            for local in sorted(referenced & set(env.activation_binds)):
                if local == step["bind"]:
                    continue
                local_undo = f"{local}_undo"
                out.append(f"{pad}let {local_undo} = {_ident(local, 'binding')}.clone();")
                undo_rename[local] = local_undo
        undo = _expr(step["undo"], env, rename=undo_rename)
        label = _string(env.name + "." + step["bind"] + ".undo")
        if is_cas:
            # result-guarded undo: the identity inverse on a `false` CAS, so
            # teardown never removes the winner's entry (`*` derefs the
            # `Arc<bool>` clone the closure owns).
            if jrn:
                out.append(
                    f"{pad}ctx.effect({label}, "
                    f"move || {{ if *{undo_name} {{ revl_journal_arm(); {undo}; "
                    f"revl_journal_disarm(); }} Ok(()) }})?;")
            else:
                out.append(
                    f"{pad}ctx.effect({label}, "
                    f"move || {{ if *{undo_name} {{ {undo}; }} Ok(()) }})?;")
        else:
            if jrn:
                out.append(
                    f"{pad}ctx.effect({label}, "
                    f"move || {{ revl_journal_arm(); {undo}; "
                    f"revl_journal_disarm(); Ok(()) }})?;")
            else:
                out.append(
                    f"{pad}ctx.effect({label}, move || {{ {undo}; Ok(()) }})?;")
    elif kind == "effect":
        for setup in step.get("setup") or []:
            _emit_setup_step(setup, env, out, indent)
        wit = _witnessed_extern_for(env, step.get("acquire"))
        if wit is not None:
            _emit_witnessed_step(env, step, wit, out, indent, bind=None)
            return
        acquire = _expr(step["acquire"], env)
        undo_rename: dict[str, str] = {}
        for req in env.reqs:
            req_undo = f"{req}_undo"
            out.append(f"{pad}let {req_undo} = {_req_ident(req, env)}.clone();")
            undo_rename[req] = req_undo
        undo = _expr(step["undo"], env, rename=undo_rename)
        jrn = _bracket_writes_host_map(step)
        if jrn:
            out.append(f"{pad}revl_journal_arm();")
        out.append(f"{pad}let _ = {acquire};")
        if jrn:
            out.append(f"{pad}revl_journal_disarm();")
        label = _string(env.name + ".effect")
        if jrn:
            out.append(
                f"{pad}ctx.effect({label}, "
                f"move || {{ revl_journal_arm(); {undo}; "
                f"revl_journal_disarm(); Ok(()) }})?;")
        else:
            out.append(f"{pad}ctx.effect({label}, move || {{ {undo}; Ok(()) }})?;")
    elif kind == "emit":
        out.append("%slet _ = %s;" % (pad, _journal_service_emit(
            step.get("expr"), env, _expr(step['expr'], env))))
        # one compensation per crossing, registered after the fire: the
        # site-spelled clause, else the extern's own declared one (item 254,
        # issues #1592 and #1902).
        for compensate_node in _emit_compensations(step, env.compensated):
            _emit_activation_compensation(env, compensate_node, out, indent)
    elif kind == "timer":
        # A `timer` step (item 57, docs/time-coeffect.md): a revertible
        # schedule. Arming the timer is the acquire, cancellation its derived
        # inverse — registered through the SAME `ctx.effect` ledger that reverts
        # a Pool or a provision, so unloading the component provably cancels the
        # timer with no orphaned interval (residue-free; the leak the residue
        # probe hunts cannot occur). The firing closure holds the body's
        # emissions and runs at activation-time stratum with the component's
        # declared capabilities — each `emit` lowers through the same path a
        # top-level emission does, so G4/G8 reach is audited. Time advances only
        # on `revl_clock_advance`, so a firing is a deterministic timeline step,
        # never a wall-clock race.
        mode = step.get("mode")
        schedule = "revl_schedule_every" if mode == "every" else "revl_schedule_after"
        interval = int(step.get("interval_ms"))
        env.timer_counter += 1
        n = env.timer_counter
        # Clone each required service the firing body may capture, under a
        # per-timer name, so the `move` closure owns its own handle and a second
        # timer (or a later step) can still use the original (no E0382). Mirrors
        # how `effect`/`let-effect` clone reqs into their undo closures.
        rename: dict[str, str] = {}
        for req in env.reqs:
            cloned = f"{req}_t{n}"
            out.append(f"{pad}let {cloned} = {_req_ident(req, env)}.clone();")
            rename[req] = cloned
        # a firing that emits an extern declaring its own `compensate` registers
        # it on the activation's accumulator, once per firing, after the fire
        # (item 254, issue #1592). The firing runs after activation, so it
        # registers the way a provide method does: through its own clone of the
        # activation `ctx`, recovering the accumulator with `revl_teardown_of`.
        compensates = any(_emit_compensations(em, env.compensated)
                          for em in step.get("body") or [])
        if compensates:
            out.append(f"{pad}let _revl_ctx_t{n} = ctx.clone();")
        out.append(f"{pad}let _revl_timer_{n} = {schedule}({interval}, move || {{")
        for em in step.get("body") or []:
            if em.get("step") != "emit":  # lowerer invariant (scope: emissions)
                raise EmitError(
                    f"timer body carries emissions only, found {em.get('step')!r}")
            out.append("%s    let _ = %s;" % (pad, _journal_service_emit(
                em.get("expr"), env, _expr(em.get('expr'), env, rename=rename))))
            for compensate_node in _emit_compensations(em, env.compensated):
                out.append(f"{pad}    let _revl_teardown = revl_teardown_of(&_revl_ctx_t{n});")
                _emit_compensation_registration(
                    env, compensate_node, env.name + ".timer.compensate", out, indent + 1,
                    rename, ctx_expr=f"_revl_ctx_t{n}", propagate=False)
        out.append(f"{pad}}});")
        # the derived inverse: cancellation, yielded into the disposer stack.
        label = _string(env.name + ".timer.undo")
        out.append(f"{pad}ctx.effect({label}, move || {{ "
                   f"revl_cancel(_revl_timer_{n}); Ok(()) }})?;")
    elif kind == "fail":
        message = _expr(step.get("message"), env)
        out.append(
            f"{pad}return Err(cordis::CordisError::with_message("
            f"cordis::ErrorCode::Plugin, {message}));"
        )
    elif kind == "if":
        out.append(f"{pad}if {_expr(step.get('cond'), env)} {{")
        for nested in step.get("then") or []:
            _emit_step(nested, env, out, indent + 1)
        if step.get("else"):
            out.append(f"{pad}}} else {{")
            for nested in step.get("else") or []:
                _emit_step(nested, env, out, indent + 1)
        out.append(f"{pad}}}")
    elif kind == "await":
        # item 131 repair: rust erases method async-ness (async-extern.md §2
        # family 2), so a req-target async op or an async-colored fn returns a
        # plain value here, not a future — a blanket `.await` is a rustc error
        # on it (`heat()` yields `String`, not `impl Future`). Only the host
        # async seam (`Job.run`, which cordis-rs drives as a real future via
        # `plugin_async`) takes `.await`; every other awaitable erases to a plain
        # blocking call, matching the go/java erasure. The A1 ordering boundary
        # is the statement position, preserved either way. This is the latent
        # tier bug item 131's widened await-step admission would otherwise make
        # live (design §5, the rust slice).
        expr = step.get("expr")
        rendered = _expr(expr, env)
        if isinstance(expr, dict) and expr.get("kind") == "host" \
                and expr.get("fn") == "Job.run":
            out.append(f"{pad}{rendered}.await;")
        elif _is_stream_next(expr, env):
            # item 130 Slice 3: `await sub.next()` blocks on the item/terminal/
            # cancel race. Two of the three outcomes are terminals and they are
            # NOT the same: `Closed` (an orderly provider close, or the owner's
            # own `close` tripping the cancel signal) is an ordinary value the
            # activation carries on from, while `Faulted` (a provider abort, or
            # an `error`-policy overflow) FAILS the activation — so the prefix,
            # subscription bracket included, reverts LIFO. Never a silent drop.
            out.append(
                f"{pad}{rendered}.map_err(|e| cordis::CordisError::with_message("
                f"cordis::ErrorCode::Plugin, e))?;")
        else:
            out.append(f"{pad}{rendered};")
    elif kind == "provide":
        key = step.get("name")
        service = step.get("service")
        pkey = _provide_local(key)
        struct = f"{env.name}{_camel(_host_key(key))}"
        fields = ", ".join(
            [f"{_ident(b, 'binding')}: {_ident(b, 'binding')}.clone()" for b in _binds(env.component)]
            + [f"{_req_ident(local, env)}: {_req_ident(local, env)}.clone()"
               for local in env.reqs]
            + _config_ctor_field(env.component, key)
        )
        out.append(f"{pad}let {pkey}_box: Box<dyn {_svc(service)}> = Box::new({struct} {{ {fields} }});")
        out.append(f"{pad}ctx.provide({_string(key)}, {pkey}_box)?;")
    elif kind == "stream-iter":
        # item 130 Slice 4: `every <x> in <sub> { … }` on this blocking tier is
        # a plain `loop` over the cancel-channel `next`, the SAME shape the go
        # tier lowers (design §4.6, the go/rust rows). It adds NO runtime
        # primitive: `next` is the Slice 1/3 protocol this tier already ships,
        # returning `Result<StreamNext, String>`. Each turn:
        #
        #   * `next` parks in the item/terminal/cancel race. A `Closed` terminal
        #     — an orderly provider close, OR the owner's own teardown tripping
        #     the cancel signal — is an ordinary value that ENDS the loop. It is
        #     not an item and never enters the body (running the effectful
        #     callback on a terminal would be the silent-data invention §1
        #     forbids);
        #   * a `Faulted` terminal is `Err(reason)`; `map_err(…)?` propagates it
        #     — it is NOT caught. The activation fails, so the accumulated prefix
        #     reverts LIFO with the subscription bracket on it and the stream
        #     closes. That is "a failed handler does not leave a subscription
        #     active" (A8, §4.7), delivered by not catching anything, exactly as
        #     the Slice 3 `await sub.next()` step above does.
        #
        # The core guarantee (§0) rides the `subscribe` bracket ABOVE the loop
        # exactly as Slices 1/3 proved it: unloading the owner trips the cancel
        # signal, the parked `next` resolves as `Closed`, the loop breaks, and
        # `close` runs on the same LIFO disposer stack — teardown never waits on
        # the provider (§9 Part A). Nested acquisitions in the body are refused
        # by the frontend (§4.7), so the body is emissions only, each rendered
        # through the same `_emit_step` path a top-level step takes.
        #
        # Slice 5's typed-event handler (`on <Event> as <e> in <sub>`) is THIS
        # loop with one gate added between the terminal test and the body — the
        # specialization §6 calls for, not a second lowering (mirrors the py
        # reference `_ComponentEmitter._stream_iter` and the go/ts emitters). The
        # contract is built ONCE above the loop, so the dedup window is constant
        # in the length of the stream; the gate sits AFTER the `next` and after
        # the terminal test, so a `Closed` still ends the loop UNVALIDATED and
        # the iteration boundary the guarantee rests on does not move. This tier
        # reports failure as `Err(String)` rather than raising, so a schema
        # violation is the `Err` `admit` hands back — the SAME shape a `Faulted`
        # from `next` takes, mapped and propagated by the SAME `?` on the line
        # above, which fails the activation and reverts the prefix LIFO with the
        # subscription bracket on it (§6, A8); a duplicate is the `Ok(false)`
        # that `continue`s and pulls the next item. The plain `every … in`
        # carries no `event` contract and lowers byte-identically to before.
        subject = _expr(step.get("subject"), env)
        bind = _ident(step["bind"], "binding")
        body = step.get("body") or []
        if not body:  # pragma: no cover — the parser rejects an empty body
            raise EmitError("an `every … in` body is empty")
        contract = step.get("event")
        gate = None
        if contract is not None:
            # name/key stay RAW: `key` indexes the delivered item's raw JSON
            # field, and the derived schema's `properties` are keyed the same
            # way, so mangling either would break the lookup. The event NAME is
            # the emitted record type the item decodes into, so it goes through
            # `_ident` in the type-name position, exactly as `_emit_types` spells
            # the struct.
            ename = _ident(contract.get("name"), "type name")
            key = contract.get("key")
            if not isinstance(key, str) or not _IDENT_RE.match(key):
                raise EmitError(f"invalid event key identifier: {key!r}")
            window = contract.get("window")
            if not isinstance(window, int) or isinstance(window, bool) or window < 1:
                raise EmitError(
                    f"event {contract.get('name')!r} has a non-positive dedup "
                    f"window {window!r} — the window is bounded by construction")
            env.stream_iter_counter += 1
            gate = f"_revl_event{env.stream_iter_counter}"
            where_ = _string(f"{env.name}: on {contract.get('name')}")
            out.append(
                f"{pad}let mut {gate} = Stream::contract("
                f"{_string(contract.get('name'))}, "
                f"{_string(json.dumps(contract.get('schema')))}, "
                f"{_string(key)}, {window});")
        out.append(f"{pad}loop {{")
        out.append(
            f"{pad}    match {subject}.next().map_err(|e| "
            f"cordis::CordisError::with_message(cordis::ErrorCode::Plugin, e))? {{")
        # a `Closed` terminal ends the loop before the body — it is a terminal,
        # not an item (mirrors the go tier's `IsStreamClosed(..) { break }`).
        # The gate below sits AFTER this arm, so a terminal is never validated.
        out.append(f"{pad}        StreamNext::Closed => break,")
        out.append(f"{pad}        StreamNext::Item({bind}) => {{")
        if gate is not None:
            # The iteration boundary is exactly here: one turn of the loop has
            # returned from the blocking `next`, so a divert while parked (the
            # owner's teardown tripping the cancel signal, which resolves
            # `next` as `Closed`) abandons the loop before the arm is entered.
            # The gate is pure and cannot park, so it never adds a second
            # suspension point the guarantee would have to account for.
            errvar = f"{gate}_err"
            out.append(f"{pad}            match {gate}.admit(&{bind}, {where_}) {{")
            out.append(f"{pad}                Ok(true) => {{}}")
            # a duplicate inside the window is collapsed, not an item: pull the
            # next one. `continue` targets the enclosing `loop`, not the `match`.
            out.append(f"{pad}                Ok(false) => continue,")
            # a schema violation is a fault by another name: propagate it
            # UNCAUGHT, exactly as the `?` above propagates a `Faulted`, so the
            # activation fails and the prefix reverts LIFO with the
            # subscription bracket on it (§6, A8, "a failed handler does not
            # leave a subscription active").
            out.append(
                f"{pad}                Err({errvar}) => return Err("
                f"cordis::CordisError::with_message(cordis::ErrorCode::Plugin, "
                f"{errvar})),")
            out.append(f"{pad}            }}")
            # `admit` already proved the shape, so this decode cannot fail on a
            # conforming item; propagating the error keeps the tier honest if it
            # somehow does, and the `Err` shape is the same fault.
            vvar = f"{gate}_value"
            dvar = f"{gate}_decode_err"
            out.append(
                f"{pad}            let {vvar} = match "
                f"serde_json::from_str::<serde_json::Value>(&{bind}) {{")
            out.append(f"{pad}                    Ok(v) => v,")
            out.append(
                f"{pad}                    Err({dvar}) => return Err("
                f"cordis::CordisError::with_message(cordis::ErrorCode::Plugin, "
                f"format!(\"{{}}: event {{}} item is not a JSON value: {{}}\", "
                f"{where_}, {_string(contract.get('name'))}, {dvar}))),")
            out.append(f"{pad}                }};")
            # the validated item decodes into the event's declared record type,
            # so the body reads `e.<field>` as an ordinary typed field access.
            out.append(
                f"{pad}            let {bind}: {ename} = "
                f"match serde_json::from_value::<{ename}>({vvar}) {{")
            out.append(f"{pad}                Ok(v) => v,")
            out.append(
                f"{pad}                Err({dvar}) => return Err("
                f"cordis::CordisError::with_message(cordis::ErrorCode::Plugin, "
                f"format!(\"{{}}: event {{}} item failed its schema: {{}}\", "
                f"{where_}, {_string(contract.get('name'))}, {dvar}))),")
            out.append(f"{pad}            }};")
            # register the item's declared record type so the body's
            # `e.<field>` accesses resolve against the struct (mirrors the go
            # tier, which registers the same binding the same way). The value is
            # the RAW type name: the type table is keyed by raw name.
            env.v3_ctx().var_types[step.get("bind")] = contract.get("name")
        # a body that does not read the item must not trip an unused-binding
        # lint on this tier; the go tier makes the same discard (`_ = o`). After
        # the event gate this discards the TYPED binding, which is the one the
        # body reads.
        out.append(f"{pad}            let _ = &{bind};")
        for nested in body:
            _emit_step(nested, env, out, indent + 3)
        out.append(f"{pad}        }}")
        out.append(f"{pad}    }}")
        out.append(f"{pad}}}")
    else:
        raise EmitError(f"unsupported component step in Rust backend: {kind!r}")


_V3_BIN_OPS = {
    "==": "==",
    "===": "==",
    "!=": "!=",
    "!==": "!=",
    "<": "<",
    ">": ">",
    "<=": "<=",
    ">=": ">=",
    "+": "+",
    "-": "-",
    "*": "*",
    "/": "/",
    "%": "%",
    "&&": "&&",
    "||": "||",
}

# Expression kinds that render as a Rust postfix-safe primary, so a `.method()`,
# `.field`, `[index]` or `.unwrap_or_else(..)` suffix can be appended without
# wrapping them in parentheses. The set is the union of both dialects' atomic
# kinds: the 2.0 primaries (`var`/`name`/`field`/`index`/`call`/`lit`) plus the
# component primaries (`req`/`config`/`host`), which never appear in a 2.0 body
# but must stay paren-free when a component `??`/receiver builds on them.
_ATOMIC_KINDS = {
    "var", "name", "field", "index", "call", "lit", "req", "config", "host",
}
_V3_HOST_ROOTS = set(_HOST_STUBS)
_V3_BUILTIN_CONSTRUCTORS = {"Some", "None", "Ok", "Err"}


def _v3_is_str(node: object, ctx: "_V3Ctx") -> bool:
    """Is this expression certainly a `Str`?

    Deliberately conservative — it answers "certainly yes" or "unknown", never
    guesses. A false positive would render a numeric `+` as a `format!` and
    produce a `String` where an `i64` is expected, so the only sources trusted
    here are a string literal, a template, a binding whose declared or
    inferred type is `Str`, and a `+` over those.
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind == "lit":
        return isinstance(node.get("value"), str)
    if kind == "interp":
        return True
    if kind in ("name", "var"):
        return ctx.var_types.get(node.get("id") or node.get("name")) == "Str"
    if kind == "bin" and node.get("op") == "+":
        return _v3_is_str(node.get("left"), ctx) or _v3_is_str(node.get("right"), ctx)
    # issue #2496: a call's declared return (`f("a") + f("b")`), a record
    # field read or a list index that is a `Str` concatenates through
    # `format!` like a `Str` local, since `String + String` is E0308. Each
    # asks `_v3_infer_type` only about a CHILD node (`_v3_infer_type` itself
    # ends in `_v3_is_str`, so asking it about this node would not return).
    if kind == "call":
        callee = node.get("callee") or {}
        if callee.get("kind") != "var":
            return False
        cn = callee.get("name")
        generic = _v3_generic_call(cn, node.get("args") or [], ctx,
                                   node.get("expected"))
        ret = ctx.fn_returns.get(cn)
        return (_v3_subst(ret, generic[1]) if generic is not None else ret) == "Str"
    # issue #2558: the component dialect spells a module callable
    # `{"kind": "fn", "name", "args"}` rather than a `call` node, so a `+` over
    # two generic calls in a provide method (`id("hi ") + id(who)`) fell past
    # every arm here: the renderer then emitted the arithmetic `(a + b)`, which
    # `cargo` rejects with E0308 because `String + String` does not exist. The
    # `fn` arm is the same question the `call` arm asks, with the callee named
    # directly instead of through a `callee` sub-node. `_v3_infer_type` already
    # has a `fn` arm, but it answers the DECLARED return there (`T`, unbound),
    # so the substitution has to happen here too.
    if kind == "fn":
        fn = node.get("name")
        generic = _v3_generic_call(fn, node.get("args") or [], ctx,
                                   node.get("expected"))
        ret = ctx.fn_returns.get(fn)
        return (_v3_subst(ret, generic[1]) if generic is not None else ret) == "Str"
    if kind == "field":
        target_ty = _v3_infer_type(node.get("target"), ctx)
        if not isinstance(target_ty, str):
            return False
        return ctx.record_field_types(target_ty).get(node.get("name")) == "Str"
    if kind == "index":
        return _list_element_type(_v3_infer_type(node.get("target"), ctx)) == "Str"
    return False


def _v3_strip_index_clone(node: object, rendered: str) -> str | None:
    """The borrow place for a `List` index read (or a field read off one) used
    in a READ-ONLY position — its already-rendered form with the trailing
    `.clone()` removed — else None (item 437d).

    revl reads a `List` element BY VALUE, so the `index` arm of `_render_expr`
    clones the element to own it, and the `field` arm clones just the field read
    off one (see there). But a read-only slot — a `==`/`!=` operand, a builtin
    receiver (every `Revl*Ops`/`Map` method takes `&self`, or clones the
    receiver itself), and a `format!`/interpolation operand (the macro borrows
    every argument) — only borrows, and Rust auto-refs the place there, so the
    clone is pure heap waste: `list_index.rvl`, the isolated worst case, drops
    from 150,000 heap allocations to zero. Only the read-only positions here are
    touched; an index read (or a field off one) in an OWNED slot (a
    `return`/`let` value, a by-value argument, a record field) still clones.
    Stripping the fixed `.clone()` suffix off the already-rendered string reuses
    it exactly, so any identifier renaming already applied is preserved and the
    place is byte-identical to the clone form minus the suffix.

    Two shapes strip: a bare `index` (`xs[i].clone()` -> `xs[i]`), and a `field`
    whose target is an `index` (`xs[i].f.clone()` -> `xs[i].f`, the field render
    having already moved the clone off the whole element and onto the field)."""
    if not (isinstance(node, dict) and rendered.endswith(".clone()")):
        return None
    kind = node.get("kind")
    if kind == "index":
        return rendered[:-len(".clone()")]
    if kind == "field":
        target = node.get("target")
        if isinstance(target, dict) and target.get("kind") == "index":
            return rendered[:-len(".clone()")]
    return None


def _v3_str_eq_borrow(node: dict, left: str, right: str,
                      ctx: "_V3Ctx") -> tuple[str, str]:
    """Compare a `Str` against a literal without allocating it (item 437b).

    `x == "lit"` rendered as `x == String::from("lit")` put the literal on the
    heap purely to compare it and drop it again: measured at 240,000 heap
    allocations against ZERO for the same comparison written by hand. std
    carries both `impl PartialEq<&str> for String` and `impl PartialEq<String>
    for &str`, so the bare `&'static str` compares in place in EITHER operand
    order and on a borrowed `&str` operand (item 282) alike.

    The literal is borrowed unless the emitter POSITIVELY knows the other
    operand is some other surface type. That is wider than "certainly `Str`",
    and deliberately so: the other operand of a `Str` literal is a `Str` by the
    checker, so the only open question is its RUST rendering, and the operands
    the emitter cannot type (a `for` binding, an extern result) are the common
    case in real code. The rule stays total on code that compiles today. A site
    spelled `X == String::from("lit")` only builds when `X: PartialEq<String>`,
    which on this tier means `X` renders as `String` or as a borrowed `&str`,
    and both of those also carry `PartialEq<&str>`. A positively-known non-`Str`
    surface type is the one case where the IR would disagree with that
    reasoning, so it keeps the owned form.

    Two literals compared to each other are both borrowed, which is
    `&str == &str`.
    """
    lnode, rnode = node.get("left"), node.get("right")
    l_lit = _v3_borrowed_str_lit(lnode)
    r_lit = _v3_borrowed_str_lit(rnode)
    if r_lit is not None and _v3_infer_type(lnode, ctx) in (None, "Str"):
        right = r_lit
    if l_lit is not None and _v3_infer_type(rnode, ctx) in (None, "Str"):
        left = l_lit
    # item 437d: a `List` index read in an `==`/`!=` operand only needs a
    # borrow — Rust auto-refs each place for `PartialEq::eq` — so drop the
    # element `.clone()` the read added. A node is a literal OR an index OR
    # neither, so this composes with the literal borrow above.
    l_place = _v3_strip_index_clone(lnode, left)
    if l_place is not None:
        left = l_place
    r_place = _v3_strip_index_clone(rnode, right)
    if r_place is not None:
        right = r_place
    return left, right


def _list_element_type(surface: object) -> str | None:
    """The element surface type of a `List[T]` surface type, else None."""
    if isinstance(surface, str):
        m = re.match(r"^List\[(.+)\]$", surface)
        if m:
            return m.group(1).strip()
    return None


def _opt_payload_type(surface: object) -> str | None:
    """The payload surface type of an `Opt[T]` surface type, else None."""
    if isinstance(surface, str):
        m = re.match(r"^Opt\[(.+)\]$", surface)
        if m:
            return m.group(1).strip()
    return None


def _v3_is_empty_list(node: object) -> bool:
    return (isinstance(node, dict) and node.get("kind") == "list"
            and not node.get("items"))


def _v3_empty_vec_elem_types(body: object, ctx: "_V3Ctx") -> dict:
    """Map each local bound to an EMPTY list literal (`let out = []`) to its
    element surface type, when the body makes it knowable.

    An empty `vec![]` gives Rust no element type, and the accumulator idiom
    (`let mut out = []` then `out = out.push(x)` / `out = res`) reaches its type
    only through later statements, so rustc reports `type annotations needed`
    (E0282). This pre-pass recovers the element type from the pushes into the
    binding and from aliasing assignments, so the `let` can be annotated
    `Vec<T>`. It is conservative -- an un-inferable binding is simply left
    unannotated (byte-identical to before) -- and runs on a scratch `var_types`
    so it never perturbs the real emission."""
    empties: set = set()

    def collect(node: object) -> None:
        if isinstance(node, dict):
            if node.get("step") in ("let", "assign") and _v3_is_empty_list(node.get("value")):
                empties.add(node.get("name"))
            for v in node.values():
                collect(v)
        elif isinstance(node, list):
            for v in node:
                collect(v)

    collect(body)
    if not empties:
        return {}

    saved = ctx.var_types
    scratch = dict(saved)
    ctx.var_types = scratch
    try:
        # Forward-infer every `let`/`assign` type (params seed `scratch`), twice
        # so a value referring to an earlier-typed local resolves; this types the
        # indexed elements / call results that later feed a push.
        def forward(node: object) -> None:
            if isinstance(node, dict):
                if node.get("step") in ("let", "assign"):
                    t = _v3_infer_type(node.get("value"), ctx)
                    if t is not None:
                        scratch[node.get("name")] = t
                elif node.get("step") == "for":
                    # `for x in xs` types the loop binding as the element of the
                    # iterable, so a push of `x` types the accumulator.
                    it = _list_element_type(_v3_infer_type(node.get("iterable"), ctx))
                    if it is not None:
                        scratch[node.get("bind")] = it
                for v in node.values():
                    forward(v)
            elif isinstance(node, list):
                for v in node:
                    forward(v)

        forward(body)
        forward(body)

        elem: dict = {n: None for n in empties}

        def value_elem(val: object) -> str | None:
            """The element surface type a value would give an empty-vec binding."""
            if _v3_is_empty_list(val):
                # The DECLARED type, when the author wrote one. `let xs:
                # List[Int] = []` carries `expected: "List[Int]"` on the
                # literal, and that annotation is the most direct answer there
                # is — but this pass only ever asked the LATER statements, so a
                # binding that is declared and then never pushed into had no
                # recovered type and emitted a bare `let xs = vec![];`. rustc
                # then refused the whole module with E0282 ("type annotations
                # needed for `Vec<_>`"), for a document py/ts/go/wasm/java all
                # compile and run. Reading the annotation first also settles the
                # accumulator that IS pushed into, one pass earlier.
                return _list_element_type(
                    val.get("expected") if isinstance(val, dict) else None)
            if isinstance(val, dict):
                if val.get("kind") == "list" and val.get("items"):
                    return _v3_infer_type(val["items"][0], ctx)
                if val.get("kind") == "builtin" and val.get("method") in ("push", "concat", "slice"):
                    tgt = val.get("target")
                    if val.get("method") == "push" and val.get("args"):
                        t = _v3_infer_type(val["args"][0], ctx)
                        if t is not None:
                            return t
                    if isinstance(tgt, dict) and tgt.get("kind") == "var" and tgt.get("name") in elem:
                        return elem[tgt.get("name")]
                if val.get("kind") in ("var", "name", "req"):
                    nm = val.get("id") or val.get("name")
                    if nm in elem and elem[nm] is not None:
                        return elem[nm]
                    return _list_element_type(scratch.get(nm))
            return None

        def contributions(node: object, acc: list) -> None:
            if isinstance(node, dict):
                if node.get("kind") == "builtin" and node.get("method") == "push":
                    tgt = node.get("target")
                    if isinstance(tgt, dict) and tgt.get("kind") == "var" \
                            and tgt.get("name") in elem and node.get("args"):
                        acc.append((tgt.get("name"), _v3_infer_type(node["args"][0], ctx)))
                if node.get("step") in ("let", "assign") and node.get("name") in elem:
                    acc.append((node.get("name"), value_elem(node.get("value"))))
                for v in node.values():
                    contributions(v, acc)
            elif isinstance(node, list):
                for v in node:
                    contributions(v, acc)

        changed = True
        while changed:
            changed = False
            acc: list = []
            contributions(body, acc)
            for name, t in acc:
                if isinstance(t, str) and elem.get(name) is None:
                    elem[name] = t
                    changed = True
        return {n: t for n, t in elem.items() if isinstance(t, str)}
    finally:
        ctx.var_types = saved


def _v3_pinned_empty_vecs(body: object, ctx: "_V3Ctx") -> set:
    """Names bound to an empty list whose element type a LATER typed use pins
    even though `_v3_empty_vec_elem_types` cannot name it (issue #2911): a
    non-empty assignment (`lines = lines.concat(r.lines)`), a bare `return`
    under a declared `List[T]`, or a bare name passed into a declared `List[T]`
    parameter. Rustc takes the type from such a use, so `_v3_stmt` leaves those
    bindings unannotated instead of refusing; everything else is refused.
    """
    nodes = list(_v3_walk_nodes(body or []))
    assigned = {n.get("name") for n in nodes
                if n.get("step") == "assign"
                and not _v3_is_empty_list(n.get("value"))}
    returned = {n["expr"].get("name") for n in nodes
                if n.get("step") == "return"
                and isinstance(n.get("expr"), dict)
                and isinstance(ctx.current_return, str)
                and ctx.current_return.startswith("List[")}
    called: set = set()
    for node in nodes:
        if node.get("kind") != "call":
            continue
        callee = node.get("callee") or {}
        params = ctx.fn_param_types.get(callee.get("name")) or []
        for i, arg in enumerate(node.get("args") or []):
            if (isinstance(arg, dict) and arg.get("kind") in ("var", "name")
                    and i < len(params) and str(params[i]).startswith("List[")):
                called.add(arg.get("name"))
    return assigned | returned | called


# The stdlib method table's UNCONDITIONAL result types — the builtins whose
# surface result does not depend on the receiver (a mirror of
# `revl.typecheck._BUILTIN_SIG`'s third column, restricted to the rows that name
# a concrete type there). The backends run standalone (`python3 emit.py ir.json`,
# no `revl` on the path), so the rows are spelled here rather than imported; a
# row that disagreed with the frontend would be caught by the byte-agreement
# corpus, which compiles through the real checker.
#
# DELIBERATELY ABSENT: `to_int` (its result differs by receiver family — `Int`
# on Int32, `Opt[Int]` on Str) and `lookup` (`Opt[@elem]`, which needs the map's
# value parameter). Both stay unknown rather than guessed.
_BUILTIN_RESULT = {
    "length": "Int", "charCodeAt": "Int", "codepoint_at": "Int",
    "indexOf": "Int", "div_trunc": "Int", "div_floor": "Int",
    "div_euclid": "Int", "mod": "Int", "size": "Int",
    "charAt": "Str", "join": "Str", "repeat": "Str", "str": "Str",
    "to_str": "Str", "to_char": "Str",
    "startsWith": "Bool", "endsWith": "Bool", "has": "Bool",
    "is_alnum": "Bool", "is_digit": "Bool", "is_alpha": "Bool",
    "is_space": "Bool", "trim": "Str",
    "split": "List[Str]", "keys": "List[Str]",
    "to_int32": "Int32",
    "field": "Any", "list": "List[Any]",
    "checked_add": "Result[Int, Str]",
    "checked_sub": "Result[Int, Str]",
    "checked_mul": "Result[Int, Str]",
    "checked_div_trunc": "Result[Int, Str]",
    "checked_div_floor": "Result[Int, Str]",
    "checked_div_euclid": "Result[Int, Str]",
    "checked_mod": "Result[Int, Str]",
}

# The `@self` rows: the result is the RECEIVER's type, so they are knowable
# exactly when the receiver is (`s.slice(..)` on a `Str` local is a `Str`).
_BUILTIN_SELF_RESULT = frozenset(("slice", "concat", "push", "set", "remove"))


def _v3_builtin_return_type(node: dict, ctx: "_V3Ctx") -> str | None:
    """The surface type of a stdlib method call (`kind == "builtin"`), when the
    table names it without needing the receiver's element type.

    Without this, a `let` bound to a method call (`let inner = name.slice(a, b)`,
    `let joined = parts.join("")`) carried NO type, so every consumer of
    `_v3_infer_type` treated it as unknown. The visible cost was at the
    `Any`-boxing site: `_coerce_any_arg` fires only on a known concrete scalar,
    so `f(inner)` against `fn f(v: Value)` emitted the bare `String` and the
    crate failed to build (E0308) — the residual blocker under
    docs/selfhost-compile.md's "native `compile_to` Stage 4".
    """
    method = node.get("method")
    result = _BUILTIN_RESULT.get(method)
    if result is not None:
        return result
    if method in _BUILTIN_SELF_RESULT:
        return _v3_infer_type(node.get("target"), ctx)
    return None


def _v3_infer_type(node: object, ctx: "_V3Ctx") -> str | None:
    """The surface type of an expression when it is knowable, else None.

    Conservative: it names a type only when the node makes it certain — a
    variable alias, an ADT construction, a free-function/extern call's declared
    return, a list literal, or a `Str`/`Float`-certain node. The result seeds
    `var_types`, so a `let`-bound local (`let dec = decode(..)`) is typed the
    same way a parameter is, and a later by-value use of it can decide whether a
    clone is needed (`_by_value_arg`).
    """
    if isinstance(node, dict):
        kind = node.get("kind")
        if kind in ("name", "var", "req"):
            return ctx.var_types.get(node.get("id") or node.get("name"))
        if kind in ("decode", "encode") and "type" in node:
            # issue #3611: `decode T from v` is a Result, `encode v` an Any
            if kind == "encode":
                return "Any"
            from revl.codec_plan import decode_error_type
            return (f"Result[{node['type']}, "
                    f"{decode_error_type(ctx.types) or 'DecodeError'}]")
        if kind == "lit":
            # A bare `Int`/`Bool` literal is a Copy scalar, so typing it keeps a
            # reused loop counter (`var i = 0` pushed each iteration) from being
            # needlessly `.clone()`d. `bool` is checked first (it subclasses int).
            value = node.get("value")
            if isinstance(value, bool):
                return "Bool"
            if isinstance(value, int):
                return "Int"
        if kind == "adt":
            return ctx.case_adt.get(node.get("case"))
        if kind == "fn":
            # issue #2558: the component dialect's call to a module callable.
            # Its type parameters are bound from the arguments exactly as the
            # `call` arm below does (issue #2495), so `id(who)` inside a provide
            # method answers the instantiation `Str`, not the declared `T`.
            fn = node.get("name")
            generic = _v3_generic_call(fn, node.get("args") or [], ctx,
                                       node.get("expected"))
            if generic is not None:
                return _v3_subst(ctx.fn_returns.get(fn), generic[1])
            if fn in ctx.fn_returns:
                return ctx.fn_returns.get(fn)
        if kind == "call" and "callee" in node:
            callee = node.get("callee") or {}
            if callee.get("kind") == "var":
                cn = callee.get("name")
                if cn in ctx.case_adt:
                    return ctx.case_adt.get(cn)
                generic = _v3_generic_call(cn, node.get("args") or [], ctx,
                                           node.get("expected"))
                if generic is not None:
                    # issue #2495: `id(p)` answers the instantiation, not `T`
                    return _v3_subst(ctx.fn_returns.get(cn), generic[1])
                if cn in ctx.fn_returns:
                    return ctx.fn_returns.get(cn)
        if kind == "list":
            return "List"
        if kind == "index":
            # a Map subscript answers the map's declared VALUE type (#957)
            if node.get("value_type"):
                return node["value_type"]
            base_ty = _v3_infer_type(node.get("target"), ctx)
            if isinstance(base_ty, str):
                inner = _list_element_type(base_ty)
                if inner is not None:
                    return inner
        if kind == "field":
            base_ty = _v3_infer_type(node.get("target"), ctx)
            if isinstance(base_ty, str):
                ft = ctx.record_field_types(base_ty).get(node.get("name"))
                if isinstance(ft, str):
                    return ft
        if kind == "record":
            # Only when the field-set names EXACTLY ONE record; a field-set
            # several records share (`{e, i}` -> `PR`/`AtExpr`) is ambiguous, so
            # this must not guess a type and clobber a binding's more specific
            # existing type. `record_by_fields` is already `None` for a shared
            # field-set, so it is the unambiguous-only signal.
            key = tuple(sorted(k for k, _ in node.get("fields") or []))
            return ctx.record_by_fields.get(key)
        if kind == "match":
            # Every arm yields the same type, so the first arm body the emitter
            # can type names the `match`'s type. This lets a `let x = match ..`
            # bound value (e.g. a lookup-with-default) carry a type, so a later
            # by-value use of it -- including one consumed inside a loop -- clones
            # under the known-non-Copy rule instead of moving (E0382).
            for arm in node.get("arms") or []:
                arm_ty = _v3_infer_type(arm.get("body"), ctx)
                if isinstance(arm_ty, str):
                    return arm_ty
        if kind == "builtin":
            return _v3_builtin_return_type(node, ctx)
    if _v3_is_str(node, ctx):
        return "Str"
    if _v3_is_float(node):
        return "Float"
    return None


def _v3_is_float(node: object) -> bool:
    """Is this expression certain to be a `Float`?

    The node-local proof first: a Float literal, a `/` (true division), a
    Float-annotated arithmetic node, or a unary minus of one. That proof
    answers for hand-written IR in the backend-ir dialect, which carries no
    annotation; it CANNOT see a `Float` that arrives through a parameter, a
    local, a field or a call, so a `${...}` operand also carries the type the
    frontend recorded. Rust's `{}` on an f64 is not the canonical form
    (`1e-7` prints as `0.0000001` and `1e21` as the full 22-digit expansion),
    so an unseen Float was a wrong string (docs/strings.md)."""
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind == "lit":
        value = node.get("value")
        return isinstance(value, float) and not isinstance(value, bool)
    if kind == "bin":
        return node.get("op") == "/" or node.get("operands") == "Float"
    if kind == "un":
        return node.get("op") == "-" and _v3_is_float(node.get("operand"))
    return node.get("interp_type") == "Float"


class _V3Analyses:
    """The whole-program scans a `_V3Ctx` needs, computed ONCE per emit (#540).

    The four scans below depend only on the module's functions and types, never
    on any per-fn emit state — yet `_V3Ctx.__init__` reran them on every
    construction, and one emit builds a ctx for functions, another for tests,
    and another for lifecycle tests (three identical reruns). `_emit_v3` now
    computes this bundle once and threads it into all three constructions, so
    the scans run once. The results are identical, so the emitted rust is
    byte-for-byte unchanged."""

    __slots__ = ("fn_borrow", "fn_list_borrow", "fn_char_view",
                 "fn_char_local", "boxed_cases", "boxed_fields")

    def __init__(self, functions: list, types: dict) -> None:
        funcs = functions or []
        self.fn_borrow = _compute_str_param_borrows(funcs)
        self.fn_list_borrow = _compute_list_param_borrows(funcs)
        self.fn_char_view, self.fn_char_local = _compute_char_views(funcs)
        self.boxed_cases, self.boxed_fields = _recursive_boxed_edges(types or {})


class _V3Ctx:
    """Names visible to lowered IR v3 expression/statement emitters."""

    def __init__(self, types: dict, functions: list, externs: list,
                 components: list | None = None,
                 analyses: "_V3Analyses | None" = None) -> None:
        self.types = types or {}
        # The reverse of `_ident` for declaration names, built once: a record
        # literal carries the EMITTED ident (`Box_`) while `var_types` /
        # `_v3_infer_type` carry the RAW surface name (`Box`), and both must
        # reach the same declaration without scanning the whole type table (or
        # confusing a declared `Box_` with `Box`).
        self.raw_by_emitted = {_ident(name, "type name"): name
                               for name in self.types}
        # issue #540: the whole-program scans (`fn_borrow`, `fn_list_borrow`,
        # the char views, the recursive-Box edges) are pure in `functions`/
        # `types`; `_emit_v3` computes them once and passes the bundle in, so
        # the three ctx builds one emit makes share it instead of rerunning it.
        if analyses is None:
            analyses = _V3Analyses(functions, self.types)
        self.function_names = {fn.get("name") for fn in functions or []}
        self.extern_names = {ext.get("name") for ext in externs or []}
        # issue #1592: emission externs that declare their own `compensate`, and,
        # while a provide method renders, the context expression a call to one
        # registers through (`self.ctx`), its label, and the one call node an
        # `emit` statement registers itself.
        self.compensated: dict = _compensated_table(externs or [])
        self.declared_ctx: str | None = None
        self.declared_label: str = ""
        self.declared_skip = None
        # issue #1369: inside a provide method that runs in a UI scope, the
        # local holding that scope (`_revl_ui`); its registrations and its
        # computer-use crossings go through it instead of `self.ctx`.
        self.ui_scope: str | None = None
        # Declared return type of every free function / extern, so a `let`
        # binding to a call can be typed (`let dec = decode(..)` -> `Reply`) and
        # a later by-value use knows to clone (see `_by_value_arg`).
        self.fn_returns: dict[str, str | None] = {
            fn.get("name"): fn.get("returns") for fn in functions or []
        }
        for ext in externs or []:
            self.fn_returns.setdefault(ext.get("name"), ext.get("returns"))
        # Free function / extern name -> its declared parameter surface types, so
        # a call site can tell which argument slots erase to the opaque
        # `cordis::Value` (an `Any`/`Value` parameter). A concrete scalar flowing
        # into such a slot must be BOXED there (`_coerce_any_arg`): the callee's
        # body recovers it through the serde_json value model the whole rust tier
        # shares (stdlib/value.rvl, stdlib/json.rvl), so passing a bare `String`/
        # `i64`/`f64`/`bool` would not even typecheck against `fn f(v: Value)`.
        # issue #2495: the type parameters of each generic function, so a call
        # binds them from its arguments (`_v3_generic_call`)
        self.fn_tparams: dict[str, list] = {
            fn.get("name"): _v3_fn_type_params(fn, types or {})
            for fn in functions or []
        }
        self.fn_param_types: dict[str, list] = {
            fn.get("name"): [p.get("type") for p in (fn.get("params") or [])]
            for fn in functions or []
        }
        for ext in externs or []:
            self.fn_param_types.setdefault(
                ext.get("name"),
                [p.get("type") for p in (ext.get("params") or [])])
        # target component name -> whether it declares a typed config struct.
        # A `spawn` acquisition uses this to build the plug-time config value:
        # `<Comp>Config { .. }` when the template has config fields, else `()`.
        self.spawn_target_has_config: dict[str, bool] = {
            comp.get("name"): bool(comp.get("config"))
            for comp in components or []
        }
        # Binding -> surface type, seeded from declared signatures and from
        # `let` right-hand sides. Rust is the only tier that needs this: `+`
        # on strings has ownership rules (`String + &str` only), so the
        # renderer must know when a `+` is a concatenation. See `_v3_is_str`.
        self.var_types: dict[str, str | None] = {}
        # Declared return type of the fn currently being emitted, so a `return`
        # of an anonymous record literal has the target-type context that
        # disambiguates a non-unique field-set (item 268). Set per fn by
        # `_emit_v3_functions`; None everywhere the context is unknown.
        self.current_return: str | None = None
        # Bindings whose reads in the fn body currently being emitted can run
        # more than once -- referenced more than once textually, or referenced
        # inside a loop body that repeats the read (#1157). A by-value use of
        # one whose surface type is unknown must clone (see `_by_value_arg`);
        # reset per fn by `_emit_v3_functions`, empty everywhere the reuse
        # context is not established.
        self.multi_use: set[str] = set()
        # issue #2905: while a `return` expression renders, the names it reads
        # exactly once outside any arrow (`_return_move_names`); a by-value use
        # of one moves instead of cloning. Empty everywhere else.
        self.return_moves: frozenset = frozenset()
        # issue #2497: reads per name in the body being rendered, so a `let`
        # nothing reads again can be typed (or refused) where rustc has no
        # later use to infer from
        self.read_counts: dict[str, int] = {}
        self.assigned_names: set[str] = set()
        # `id()` of every `for` node whose bare-name iterable is dead after the
        # loop and so may be MOVED rather than `.clone()`d (item 437f); reset per
        # fn by `_emit_v3_functions`, empty in every other emit context.
        self.movable_for_iterables: set[int] = set()
        # Local name -> element surface type for a binding introduced as an empty
        # `vec![]` (E0282 annotation); reset per fn by `_emit_v3_functions`, empty
        # in every other emit context (no empty-vec annotation needed there).
        self.vec_elems: dict = {}
        # Names bound to an empty `vec![]` whose element type a LATER typed use
        # pins even though this emitter cannot name it (issue #2911). Rustc
        # infers those, so they are emitted unannotated; a binding in neither
        # this set nor `vec_elems` is refused by `_v3_stmt`.
        self.vec_pinned: set = set()
        # Free function name -> set of parameter INDICES lowered to `&str`
        # (read-only `Str` params, item 282). Computed once from the whole
        # function list so a call site knows which argument slots take a borrow;
        # shared by every ctx (function bodies, tests, lifecycle tests).
        self.fn_borrow: dict[str, frozenset] = analyses.fn_borrow
        self.fn_list_borrow: dict[str, frozenset] = analyses.fn_list_borrow
        # Parameters of the function CURRENTLY being emitted that are borrowed
        # `&str` (a subset of its `Str` params). Set per fn by
        # `_emit_v3_functions`, empty in every other emit context, so a read of a
        # borrowed param renders as the `&str` it already is.
        self.borrowed_params: set[str] = set()
        self.borrowed_list_params: set[str] = set()
        # Free function name -> parameter INDICES carrying a synthetic
        # `&[char]` view (item 277), so a call site knows the extra arguments
        # to append. Computed once from the whole function list, like
        # `fn_borrow`, so every body that can call one agrees on the shape.
        # `fn_char_local` names the `pub` entries that collect once into a
        # local instead (their signature never changes, so no call site moves).
        self.fn_char_view, self.fn_char_local = (
            analyses.fn_char_view, analyses.fn_char_local)
        # Bindings of the function CURRENTLY being emitted that hold a char
        # view: revl name -> (index expression, argument expression). Set per
        # fn by `_emit_v3_functions`; empty in every other emit context, where
        # a viewed call materialises its view at the call site instead.
        self.char_view_vars: dict[str, tuple] = {}
        self.case_adt: dict[str, str | None] = {}
        self.case_payload: dict[str, str | None] = {}
        self.record_by_fields: dict[tuple[str, ...], str | None] = {}
        # Recursive-ADT edges that carry a `Box` indirection (E0072), keyed by
        # RAW `(enum, case)` / `(record, field)` — the same keys
        # `_recursive_boxed_edges` and `_emit_v3_types` use, so construction Box-
        # wraps exactly the edges the declaration boxed.
        self.boxed_cases, self.boxed_fields = (
            analyses.boxed_cases, analyses.boxed_fields)
        for name, spec in self.types.items():
            _ident(name, "type name")
            if spec.get("kind") == "record":
                key = tuple(sorted((spec.get("fields") or {}).keys()))
                self.record_by_fields[key] = name if key not in self.record_by_fields else None
            elif spec.get("kind") == "variant":
                for case in spec.get("cases") or []:
                    cname = case.get("name")
                    payload = case.get("payload")
                    self.case_payload[cname] = payload
                    if cname in self.case_adt:
                        self.case_adt[cname] = None
                    else:
                        self.case_adt[cname] = name

    def field_is_boxed(self, type_ident: str, field: str) -> bool:
        """Whether the record whose EMITTED name is `type_ident` carries `field`
        behind a `Box` (a recursive struct-field edge, E0072). `boxed_fields` is
        keyed by the raw type name, so map the mangled ident back; empty in the
        common case (recursion is broken at an enum payload, needing no boxed
        field), so this is a cheap no-op then."""
        if not self.boxed_fields:
            return False
        for raw in self.types:
            if _ident(raw, "type name") == type_ident:
                return (raw, field) in self.boxed_fields
        return False

    def _records_with_fields(self, key: tuple[str, ...]) -> list[str]:
        """Every declared record whose field-set is EXACTLY `key`, sorted for a
        stable, name-independent choice."""
        return sorted(
            name
            for name, spec in self.types.items()
            if spec.get("kind") == "record"
            and tuple(sorted((spec.get("fields") or {}).keys())) == key
        )

    def _same_shape(self, names: list[str]) -> bool:
        """True when every named record in `names` declares the same field ->
        type mapping, so they are interchangeable and picking any one emits a
        correct struct for a literal that names none of them explicitly."""
        shapes = {
            tuple(sorted((self.types[n].get("fields") or {}).items()))
            for n in names
        }
        return len(shapes) == 1

    def _disambiguate_record(self, key: tuple[str, ...], expected: str | None,
                             what: str) -> str:
        """Resolve an anonymous record with field-set `key` to a named struct.

        Preference order (item 268): a declared target type whose field-set
        matches exactly (`return`/`let`/nested-field context); then a record
        that uniquely owns the field-set; then, when several records share it,
        a deterministic pick, but only when those records are structurally
        identical, so the choice cannot emit an ill-typed struct."""
        candidates = self._records_with_fields(key)
        if expected is not None and expected in candidates:
            return expected
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) >= 2 and self._same_shape(candidates):
            return candidates[0]
        if not candidates:
            raise EmitError(
                f"cannot infer Rust struct type for record {what} with fields "
                f"{list(key)!r}: no record declares exactly those fields"
            )
        raise EmitError(
            f"cannot infer Rust struct type for record {what} with fields "
            f"{list(key)!r}: {candidates!r} share them and differ in shape; "
            f"annotate the target type"
        )

    def record_type_for_fields(self, fields: list[str],
                               expected: str | None = None) -> str:
        key = tuple(sorted(fields))
        return _ident(self._disambiguate_record(key, expected, "literal"),
                      "type name")

    def record_field_types(self, type_name: str) -> dict[str, str | None]:
        """The declared field -> type map of a record type, so a field VALUE can
        be lowered with its target type as context. Empty for a
        synthesized/unknown name.

        Callers pass either the RAW surface name (a declared type read from
        `var_types`/`_v3_infer_type`) or the EMITTED ident (a record literal).
        The raw key wins when it exists, because a declared `Box_` is a
        different declaration from the `Box` that mangles to `Box_`; otherwise
        the ident is resolved through the `_ident` reverse map.
        """
        raw = (type_name if type_name in self.types
               else self.raw_by_emitted.get(type_name))
        spec = self.types.get(raw) if raw is not None else None
        record = isinstance(spec, dict) and spec.get("kind") == "record"
        return dict(spec.get("fields") or {}) if record else {}

    def declaration_params(self, type_name: str) -> frozenset:
        """The type parameters of the record/variant whose RAW or EMITTED ident
        is `type_name` (empty for a non-generic or unknown declaration). A field
        typed as one of these is a parameter, not the erased `Value`."""
        raw = (type_name if type_name in self.types
               else self.raw_by_emitted.get(type_name))
        spec = self.types.get(raw) if raw is not None else None
        return frozenset(spec.get("params") or []) if spec else frozenset()

    def record_type_for_names(self, names: list[str],
                              expected: str | None = None) -> str:
        # Destructuring names a (possibly proper) subset of the record's fields,
        # so this stays subset-based; but when several records admit the subset
        # the same target-type context and structural-identity tie-breakers the
        # literal side uses resolve it, so the two agree on one name (item 268).
        wanted = set(names)
        candidates = sorted(
            name
            for name, spec in self.types.items()
            if spec.get("kind") == "record" and wanted <= set(spec.get("fields") or {})
        )
        if expected is not None and expected in candidates:
            return _ident(expected, "type name")
        if len(candidates) == 1:
            return _ident(candidates[0], "type name")
        if len(candidates) >= 2 and self._same_shape(candidates):
            return _ident(candidates[0], "type name")
        raise EmitError(
            f"cannot infer Rust struct type for record destructuring {names!r}"
        )

    def constructor(self, name: str, args: list[str]) -> str:
        adt = self.case_adt.get(name)
        if adt is not None:
            # `case_adt` stores the RAW enum name (type inference at
            # `_infer_type` reads it back against the raw `types` keys); the
            # emitted `Enum::Case` prefix must match the DEFINITION, which ran
            # the enum name through `_ident(.., "type name")`, so mangle here
            # too — otherwise an enum shadowing a Rust prelude name (or keyword)
            # emits `Option::Foo` against a `pub enum Option_` (#552 B2).
            enum = _ident(adt, "type name")
            payload = self.case_payload.get(name)
            if payload is None:
                if args:
                    raise EmitError(f"`{name}` takes no payload")
                return f"{enum}::{name}"
            if len(args) != 1:
                raise EmitError(f"`{name}` takes exactly one payload argument")
            arg = args[0]
            if (adt, name) in self.boxed_cases:
                # recursive payload -> the variant holds `Box<Payload>` (E0072);
                # move the constructed payload onto the heap to match.
                arg = f"Box::new({arg})"
            return f"{enum}::{name}({arg})"
        if name == "None":
            if args:
                raise EmitError("`None` takes no arguments")
            return "None"
        if name in ("Some", "Ok", "Err"):
            if len(args) != 1:
                raise EmitError(f"`{name}` takes exactly one argument")
            return f"{name}({args[0]})"
        if name in self.case_adt:
            raise EmitError(f"ambiguous ADT constructor {name!r}")
        raise EmitError(f"unknown ADT constructor {name!r}")

    def match_pattern(self, arm: dict) -> str:
        pattern = arm.get("pattern")
        if pattern == "_":
            return "_"
        bind = arm.get("bind")
        adt = self.case_adt.get(pattern)
        if adt is not None:
            prefix = f"{_ident(adt, 'type name')}::{pattern}"
        elif pattern in _V3_BUILTIN_CONSTRUCTORS:
            prefix = pattern
        elif pattern in self.case_adt:
            raise EmitError(f"ambiguous match case {pattern!r}")
        else:
            raise EmitError(f"unknown match case {pattern!r}")
        if bind:
            return f"{prefix}({_ident(bind, 'match bind')})"
        return prefix



def _binop(node: dict, ctx: _V3Ctx, rename: dict[str, str]) -> str:
    """Render one `bin` node: the binary-operator arm of `_render_expr`, the
    one expression renderer of this tier (the component `_expr` delegates to
    it). `ctx` and `rename` are passed through to the operand renderings."""
    if node.get("op") == "??":
        # `a ?? b` (docs/syntax-2.0.md §3.2): `Opt[T]` is `Option<T>` on
        # this tier, so the absent case is `None`. `unwrap_or_else` keeps
        # `b` lazy — `??` must not evaluate its right operand when `a` is
        # present, and `unwrap_or` would evaluate it unconditionally. This
        # is the sole `??` lowering; both dialects funnel through here now.
        left = _render_expr(node["left"], ctx, rename)
        if node["left"].get("kind") not in _ATOMIC_KINDS:
            left = f"({left})"
        default = _render_expr(node["right"], ctx, rename)
        # The DEFAULT-ARM half of the `Any`-boxing coercion: an
        # `Opt[Any]` is `Option<Value>`, so `unwrap_or_else` must yield a
        # `Value` — a concrete `3` default is E0308 there exactly as it
        # would be in a `Value` parameter slot. Fires only when the left
        # operand's `Opt[..]` payload is known (`_coerce_any_arg` is itself
        # a no-op unless that payload erases to `Value`).
        payload = _opt_payload_type(_v3_infer_type(node["left"], ctx))
        if payload is not None:
            default = _coerce_any_arg(node["right"], default, payload, ctx)
        return f"{left}.unwrap_or_else(|| {default})"
    if node.get("op") == "+" and (
            _v3_is_str(node.get("left"), ctx) or _v3_is_str(node.get("right"), ctx)):
        # Rust's `+` on strings takes `String + &str` only: `&str + String`
        # and `String + String` are both errors, and which one a revl `+`
        # becomes depends on where each side came from. `format!` accepts
        # every combination and always yields `String`, which is what `Str`
        # lowers to. (Both spellings shipped broken until `cargo check` ran
        # over the emitted code — docs/conformance.md.)
        return (f'format!("{{}}{{}}", {_render_expr(node["left"], ctx, rename)}, '
                f'{_render_expr(node["right"], ctx, rename)})')
    if node.get("op") in ("&", "|", "^", "<<", ">>"):
        # Int32 bitwise operators (item 366, docs/arithmetic.md). `& | ^`
        # are native on i32 and never trap. Shifts mask the count to 0..31
        # (mod 32): rust panics on a shift amount >= 32, so masking keeps
        # `<<`/`>>` panic-free, and it matches wasm/JS. `<<` drops the high
        # bits (i32 two's complement); `>>` on the signed i32 is arithmetic.
        left = _render_expr(node["left"], ctx, rename)
        right = _render_expr(node["right"], ctx, rename)
        if node["op"] in ("&", "|", "^"):
            return f"({left} {node['op']} {right})"
        return f"({left} {node['op']} (({right}) & 31))"
    op = _V3_BIN_OPS.get(node.get("op"))
    if op is None:
        raise EmitError(f"unsupported binary operator {node.get('op')!r}")
    left = _render_expr(node["left"], ctx, rename)
    right = _render_expr(node["right"], ctx, rename)
    if node.get("op") in ("+", "-", "*") and node.get("operands") == "Int":
        # Int is bounded 64-bit and overflow TRAPS (docs/arithmetic.md):
        # silent wraparound is the failure mode revl exists to remove, and
        # rust only checks in debug builds by default.
        m = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul"}[node["op"]]
        return (f'({left}).{m}({right}).expect("revl: Int overflow")')
    if node.get("op") in ("+", "-", "*") and node.get("operands") == "Int32":
        # Int32 traps at the i32 edge; rust's own `*`/`+`/`-` only check in
        # debug, so the checked forms make it release-safe too
        # (docs/arithmetic.md).
        m = {"+": "checked_add", "-": "checked_sub", "*": "checked_mul"}[node["op"]]
        return (f'({left}).{m}({right}).expect("revl: Int32 overflow")')
    if node.get("op") == "%" and node.get("operands") in ("Int", "Int32"):
        # The truncated remainder is defined for every pair rust's `%` is,
        # plus one: `Int.MIN % -1` is 0 (the true quotient is what does not
        # fit, not the remainder). Rust's `%` PANICS there anyway, because
        # it computes the quotient on the way — so this tier faulted where
        # py/ts/go/java/wasm all answer 0. `wrapping_rem` is the same
        # operation everywhere else and still panics on a zero divisor,
        # which is the fault every tier does give.
        return f"({left}).wrapping_rem({right})"
    if node.get("op") == "/" and node.get("operands") in ("Int", "Int32"):
        # `/` is true division and yields Float (docs/arithmetic.md), but
        # rust `/` on two i64 is integer division — it would compute 3 for
        # `7 / 2` and then fail to typecheck against the f64 the checker
        # declared. Widen both sides; IEEE division on f64 follows, so a
        # zero divisor gives +/-inf rather than the i64 panic.
        return f"(({left}) as f64 / ({right}) as f64)"
    if node.get("op") in ("==", "!="):
        left, right = _v3_str_eq_borrow(node, left, right, ctx)
    return f"({left} {op} {right})"


def _render_expr(node: dict, ctx: _V3Ctx, rename: dict[str, str] | None = None,
                 expected: str | None = None) -> str:
    """Lower one IR expression node to a Rust expression.

    This is the *single* expression renderer for the Rust tier. It covers both
    IR dialects a document can mix:

    * the component ("v1") dialect — ``req``/``config``/``host``/``format``/
      ``fn`` and the component-shaped ``call`` (``target``/``method``); and
    * the 2.0 dialect — ``callee``/``args`` calls, ``match``, ``arrow``, ADTs,
      the stdlib ``builtin`` surface, string ``+`` via ``format!``, …

    Where a kind exists in *both* dialects the renderer dispatches on **shape**
    (which distinguishing keys are present), never on kind alone — see ``call``,
    which reads ``callee`` for the 2.0 form and ``target``/``method`` for the
    component form. ``rename`` is the component-capture map (``pool`` ->
    ``self.pool``); a 2.0 body passes no rename, so the map is simply empty
    there. String literals lower to owned ``String`` in every position (revl
    ``Str`` is ``String``), so no dialect-specific literal coercion is needed.
    """
    if not isinstance(node, dict) or "kind" not in node:
        raise EmitError(f"malformed expression: {node!r}")
    # An implicit Int -> Float coercion site (docs/arithmetic.md). This tier
    # is the one that *refused* `ident(3)` with E0308 before the marker
    # existed — the widening was real but invisible; now it is emitted.
    if node.get("widen") == "Float":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"({_render_expr(inner, ctx, rename)} as f64)"
    # An Int32 -> Int widening site (docs/arithmetic.md): i32 does not coerce to
    # i64 in Rust (E0308), so the lossless widening is written where the
    # frontend marked it, exactly as the Float case is.
    if node.get("widen") == "Int":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"({_render_expr(inner, ctx, rename)} as i64)"
    rename = rename or {}
    kind = node["kind"]

    if kind in ("decode", "encode") and "type" in node:
        # issue #3611: a call into the codec functions `_rs_codec_section` writes
        from revl.codec_plan import mangle
        value = _render_expr(node["value"], ctx, rename)
        form = "decode" if kind == "decode" else "encode"
        return f"revl_{form}_{mangle(node['type'])}(&({value}))"

    if kind == "lit":
        return _rust_v3_lit(node)

    if kind == "name":
        # A component capture (`self.pool`) arrives via the rename map already
        # rendered as a Rust expression; otherwise it is a plain identifier.
        original = node.get("id")
        if rename and original in rename:
            return rename[original]
        return _ident(original, "name")

    if kind == "var":
        name = node.get("name")
        # a keyword-named local/case is renamed at its *use* the same way
        # `_ident` renamed it at its declaration (item 165); the built-in
        # constructors (`Ok`/`Some`/…) are native Rust and never keywords
        mangled = _ident(name, "name")
        if name in ctx.case_adt:
            adt = ctx.case_adt.get(name)
            if adt is not None:
                return f"{_ident(adt, 'type name')}::{mangled}"
            raise EmitError(f"ambiguous ADT case name {name!r}")
        if name in _V3_BUILTIN_CONSTRUCTORS:
            return name
        return mangled

    if kind == "req":
        # component dialect: a required capability, possibly a `self.`-capture.
        original = node.get("name")
        if rename and original in rename:
            return rename[original]
        return _ident(original, "requirement")

    if kind == "config":
        # Component guards (`if (config.n < 1) { fail .. }`) reach this renderer
        # through the surrounding `bin`/`un` node, and `_method_body`/setup put a
        # local `let config = <Comp>Config { .. }` in scope, so config reads the
        # same way whether it arrives via the component or the 2.0 path. Inside a
        # provide-method body there is no local `config`, so the method rename map
        # points the base at the captured struct field (`self.config`).
        base = (rename.get("config") if rename else None) or "config"
        return f"{base}.{_ident(node.get('field'), 'config field')}.clone()"

    if kind == "host":
        # component dialect: `Pool.open(..)` -> `Pool::open(..)`.
        fn = node.get("fn")  # e.g. "Pool.open"
        if node.get("replay"):
            # item 130 §4.5: a provider-side `replay(…)` declaration this tier
            # cannot honour. Refused rather than dropped — a declared backlog
            # nothing holds is the same vacuous durability claim the consumer's
            # request would be, one end earlier.
            _refuse_unlowered_stream_surface(node, "cordis-rs")
        host, _, method = fn.partition(".")
        rendered = [_render_expr(a, ctx, rename) for a in node.get("args") or []]
        return f"{host}::{_mname(method)}({', '.join(rendered)})"

    if kind == "subscribe":
        # item 130 Slice 3 (design §4.6, the rust row): this tier ERASES the
        # async color — `next` blocks on the item/terminal/CANCEL race and
        # `close` trips the cancel signal, so the bracket inverse is reachable
        # off the teardown thread even while a `next` is parked.
        _refuse_unlowered_stream_surface(node, "cordis-rs")
        policy = node.get("policy") or "error"
        capacity = int(node.get("buffer") or 0)
        stream = _stream_chain(node.get("stream") or {},
                               node.get("stages") or [], ctx, rename)
        return (f"Stream::subscribe(&{stream}, {_string(policy)}, "
                f"{capacity}usize)")

    if kind == "format":
        # component dialect: `$0`/`$1` template -> Rust `format!`.
        template = node.get("template") or ""
        args = [_render_expr(a, ctx, rename) for a in node.get("args") or []]
        return _format(template, args)

    if kind == "fn":
        # component dialect: a free-function call `name(..)`.
        name = _ident(node.get("name"), "function")
        borrow = ctx.fn_borrow.get(node.get("name"), frozenset())
        list_borrow = ctx.fn_list_borrow.get(node.get("name"), frozenset())
        fn_arg_nodes = node.get("args") or []
        fn_arg_exprs = [_render_expr(a, ctx, rename) for a in fn_arg_nodes]
        rendered = [
            _borrow_str_arg(a, r, ctx) if idx in borrow
            else _borrow_list_arg(a, r, ctx) if idx in list_borrow
            else _by_value_arg(a, r, ctx)
            for idx, (a, r) in enumerate(zip(fn_arg_nodes, fn_arg_exprs))
        ]
        # item 277: a viewed callee takes its `&[char]` companions last.
        rendered += _char_view_args(
            node.get("name"), fn_arg_nodes, fn_arg_exprs, ctx)
        return _declared_call(node, f"{name}({', '.join(rendered)})", ctx)

    if kind == "adt":
        # tagged ADT construction: user variants -> `Enum::Case(..)`, built-in
        # Result -> native `Ok(..)`/`Err(..)`. Reuses the constructor logic
        # the call/var paths already use.
        adt_args = node.get("args") or []
        return ctx.constructor(
            node["case"],
            [_by_value_arg(a, _render_expr(a, ctx, rename), ctx) for a in adt_args]
        )

    if kind == "bin":
        return _binop(node, ctx, rename)

    if kind == "un":
        operand = _render_expr(node.get("operand"), ctx, rename)
        if node.get("op") == "!":
            return f"(!{operand})"
        if node.get("op") == "~":
            # Int32 bitwise complement (item 366): rust spells bitwise NOT on
            # an integer as `!` (the same token it uses for logical not on
            # bool). A bit op, so it never traps.
            return f"(!{operand})"
        if node.get("op") == "-":
            # `-Int.MIN` is 2^63 and must trap, the same as `0 - Int.MIN`
            # (docs/arithmetic.md). Rust's own unary minus only checks in DEBUG
            # builds, so the bare operator gave the guarantee in `cargo test`
            # and silently wrapped in a release profile — the same reason the
            # `+`/`-`/`*` arms above reach for the `checked_*` family. go, py,
            # ts and java all impose the bound here unconditionally.
            if node.get("operands") in ("Int", "Int32"):
                width = "Int32" if node["operands"] == "Int32" else "Int"
                return (f'({operand}).checked_neg()'
                        f'.expect("revl: {width} overflow")')
            return f"(-{operand})"
        raise EmitError(f"unsupported unary operator {node.get('op')!r}")

    if kind == "call":
        # Shape dispatch: the 2.0 form carries `callee`; the component form
        # carries `target`/`method`. Reading the wrong child would silently emit
        # the wrong receiver, so the presence of `callee` — not the kind — is
        # what selects the form.
        if "callee" in node:
            callee_node = node.get("callee") or {}
            arg_nodes = node.get("args") or []
            # issue #2545: a generic callee is bound once, up front, so the
            # type each argument flows into can bind a return-only type
            # parameter of a call in that argument
            outer_name = (callee_node.get("name")
                          if callee_node.get("kind") == "var" else None)
            outer_generic = _v3_generic_call(outer_name, arg_nodes, ctx,
                                             node.get("expected") or expected)
            arg_exprs = [
                _render_expr(a, ctx, rename, expected=_v3_arg_expected(
                    outer_name, outer_generic, i, a, ctx))
                for i, a in enumerate(arg_nodes)]
            args = ", ".join(arg_exprs)
            # A method/host call MOVES each by-value argument into the callee, so
            # a reused non-Copy argument (`amb.push(cn)` then `ct.remove(&cn)`,
            # `surf.insert(e.parent, ..)` then a later `e.parent`) is cloned under
            # the reuse rule; a borrowed key (`get`/`remove`) keeps its `&`.
            reuse_args = [
                _by_value_reuse(a, r, ctx) for a, r in zip(arg_nodes, arg_exprs)
            ]
            if callee_node.get("kind") == "field":
                target_node = callee_node.get("target") or {}
                method = callee_node.get("name")
                if target_node.get("kind") == "var" and target_node.get("name") in _V3_HOST_ROOTS:
                    hargs = list(reuse_args)
                    if target_node["name"] == "Map" and method in ("get", "remove") and arg_exprs:
                        # FR-4: the host Map borrows its key, so the caller keeps
                        # owning it (read-then-write on one key compiles).
                        hargs = [f"&{arg_exprs[0]}", *reuse_args[1:]]
                    return f"{target_node['name']}::{_mname(method)}({', '.join(hargs)})"
                target = _render_expr(target_node, ctx, rename)
                if target_node.get("kind") not in _ATOMIC_KINDS:
                    target = f"({target})"
                margs = reuse_args
                if (target_node.get("kind") == "var"
                        and method in ("get", "remove")
                        and str(ctx.var_types.get(target_node.get("name") or "") or "")
                            .startswith("Map[")):
                    # FR-4: same borrow for a host-Map binding read through a
                    # 2.0-style callee (`store.get(k)` in a pure fn body).
                    margs = ([f"&{arg_exprs[0]}", *reuse_args[1:]] if arg_exprs else [])
                return f"{target}.{_ident(method, 'method')}({', '.join(margs)})"
            callee_name = callee_node.get("name") if callee_node.get("kind") == "var" else None
            if callee_name is not None and (
                callee_name in ctx.case_adt or callee_name in _V3_BUILTIN_CONSTRUCTORS
            ):
                # An ADT/Some/Ok payload MOVES its value in (an owned slot like a
                # record field), so a non-Copy payload is cloned via `_by_value_arg`.
                return ctx.constructor(callee_name, [
                    _by_value_arg(a, r, ctx)
                    for a, r in zip(arg_nodes, arg_exprs)])
            callee = _render_expr(callee_node, ctx, rename)
            if callee_node.get("kind") not in _ATOMIC_KINDS:
                callee = f"({callee})"
            # A free-function / function-value call passes its arguments by value
            # (revl value semantics), so a non-Copy value or `impl Fn` argument
            # reused after the call would otherwise move (E0382). A read-only
            # `Str` param the callee lowered to `&str` takes a borrow instead of
            # a clone (item 282), so its whole string is never copied at the call.
            borrow = ctx.fn_borrow.get(callee_name, frozenset())
            list_borrow = ctx.fn_list_borrow.get(callee_name, frozenset())
            # Declared parameter surface types, so a concrete scalar reaching an
            # `Any`/`Value` slot is boxed (`_coerce_any_arg`). A borrowed `&str`
            # slot (item 282) is never an `Any` slot, so the two never overlap.
            param_types = ctx.fn_param_types.get(callee_name, [])
            generic = outer_generic
            if generic is not None:
                # issue #2495: a slot typed by the callee's type parameter is
                # the instantiation the arguments bind, never the erased
                # `Value`, so it is not boxed
                param_types = generic[0]
            bv_args = [
                _borrow_str_arg(a, r, ctx) if idx in borrow
                else _borrow_list_arg(a, r, ctx) if idx in list_borrow
                else _coerce_any_arg(
                    a, _by_value_arg(a, r, ctx),
                    param_types[idx] if idx < len(param_types) else None, ctx)
                for idx, (a, r) in enumerate(zip(node.get("args") or [], arg_exprs))
            ]
            # item 277: a viewed callee takes its `&[char]` companions last.
            bv_args += _char_view_args(callee_name, arg_nodes, arg_exprs, ctx)
            # issue #2545: a return-only type parameter is written at the call
            callee += _v3_turbofish(callee_name, generic, ctx)
            return f"{callee}({', '.join(bv_args)})"
        # component form: `target.method(args)`.
        target = node.get("target") or {}
        method = _method_ident(node.get("method"))
        arg_nodes = node.get("args") or []
        arg_exprs = [_render_expr(a, ctx, rename) for a in arg_nodes]
        recv_ty = str(
            ctx.var_types.get(target.get("id") or target.get("name") or "") or "")
        is_host_map = recv_ty.startswith("Map[")
        if (is_host_map and node.get("method") in ("get", "remove")):
            # FR-4: the host Map borrows its key (revl `Str` keys), so the
            # caller keeps owning it — a component that reads then writes the
            # same key (the session ledger) compiles without a clone.
            if arg_exprs:
                arg_exprs[0] = f"&{arg_exprs[0]}"
            args = ", ".join(arg_exprs)
        elif is_host_map:
            # Other host-Map methods (`insert`, ...) are calls on the
            # first-party generic `Map<V>`; the value is MOVED in, so a reused
            # non-Copy argument still clones under the reuse rule.
            args = ", ".join(
                _by_value_reuse(a, r, ctx) for a, r in zip(arg_nodes, arg_exprs))
        else:
            # A service-method call passes its arguments by value (revl value
            # semantics): the generated trait methods take `String`/records/ADTs
            # by value, so a non-Copy variable reused after the call would move
            # (E0382) — the item-93 argument clone, extended to service-call
            # arguments (roadmap item 101). Copy scalars and fresh temporaries
            # are untouched.
            args = ", ".join(
                _by_value_arg(a, r, ctx) for a, r in zip(arg_nodes, arg_exprs)
            )
        if target.get("kind") == "req":
            recv = _ident(target.get("name"), "requirement")
            if rename and target.get("name") in rename:
                recv = rename[target.get("name")]
        else:
            recv = _render_expr(target, ctx, rename)
        return f"{recv}.{method}({args})"

    if kind == "field":
        target_node = node.get("target")
        target = _render_expr(target_node, ctx, rename)
        if (target_node.get("kind") == "index"
                and target.endswith(".clone()")):
            # item 437d: a field read off a `List` index read cloned the WHOLE
            # element — every sibling field — only to move one field out
            # (`xs[i].clone().kind`). Borrow the element place and clone just
            # the field read: strictly less copied, and valid in every position
            # the whole-element clone was, since the result is still an owned
            # value. A read-only caller (`==`/`!=`, a builtin receiver, an
            # interpolation operand) then strips even this field clone via
            # `_v3_strip_index_clone`, so the read-only sites allocate nothing.
            place = target[: -len(".clone()")]
            if node.get("sized_length"):
                return f"{place}.revl_length()"
            field = _ident(node.get("name"), "field")
            if _boxed_field_read(node, ctx):
                # issue #919: the declaration holds this recursive field as a
                # `Box`, so the read has to unbox it back to the declared type.
                return f"(*{place}.{field}).clone()"
            return f"{place}.{field}.clone()"
        if target_node.get("kind") not in _ATOMIC_KINDS:
            target = f"({target})"
        if node.get("sized_length"):
            # item 104 (cross-tier): property-form `.length` on a sized value in
            # a component position — the code-point (Str) / element (List) count
            # via the helper trait (`String::len` is bytes), the same as the
            # `len` node, NOT a struct field access.
            return f"{target}.revl_length()"
        field = _ident(node.get("name"), "field")
        if _boxed_field_read(node, ctx):
            # issue #919: a `Box` struct field is a place, not the declared
            # value, and Rust does not auto-deref it in value position. Unbox
            # into the place `_by_value_*` then clones at a by-value reuse site.
            return f"(*{target}.{field})"
        return f"{target}.{field}"

    if kind == "index":
        target_node = node.get("target")
        target = _render_expr(target_node, ctx, rename)
        if target_node.get("kind") not in _ATOMIC_KINDS:
            target = f"({target})"
        if node.get("key_type") is not None:
            # A `Map` subscript reads by KEY (issue #957). The positional form
            # below cast the key to `usize`, which for a `Map[Str, V]` is
            # `E0605: non-primitive cast: String as usize` — the tier did not
            # compile at all. This is `lookup`'s own lowering (`.get(&k)`) with
            # the miss turned into the fault every tier now takes: `HashMap`'s
            # own `Index` already panics on a miss, so the only thing added is
            # the shared reason.
            return (f"({target}).get(&{_render_expr(node['index'], ctx, rename)})"
                    f'.cloned().expect("{_MAP_MISS_MSG}")')
        # revl Int is i64; Rust indexing wants usize.
        return f"({target})[({_render_expr(node['index'], ctx, rename)}) as usize].clone()"

    if kind == "if":
        # Each branch tail is a value position: a bare non-Copy binding reused
        # after the `if`-expression must clone here or the later read borrows a
        # moved value (E0382). A fresh temporary or a Copy scalar stays bare.
        # A FIELD tail (`decl.caps`) gets the same treatment through
        # `_by_value_field_clone` (issue #3627): the ternary branch was the one
        # value position the body-level reuse signal did not reach, so the
        # branch moved the field and a later read of it in the same record
        # literal borrowed a moved value (E0382).
        def _branch_tail(branch: object) -> str:
            rendered = _render_expr(branch, ctx, rename)
            field_clone = _by_value_field_clone(branch, rendered, ctx)
            if field_clone is not None:
                return field_clone
            return _by_value_tail(branch, rendered, ctx)
        then_v = _branch_tail(node["then"])
        else_v = _branch_tail(node["else"])
        return f"if {_render_expr(node['cond'], ctx, rename)} {{ {then_v} }} else {{ {else_v} }}"

    if kind == "record_update":
        raise EmitError(
            "functional record update `{r | f = e}` is not emitted by the rust "
            "backend yet (implemented tiers: python, typescript) — see "
            "docs/records.md §6; lift it into a helper fn instead")

    if kind == "record":
        fields = node.get("fields") or []
        type_name = ctx.record_type_for_fields([k for k, _ in fields], expected)
        # The struct's declared field types, so a field VALUE that is itself an
        # anonymous record with an ambiguous field-set resolves to the type this
        # struct declares for it (`expected`), the same target-type context a
        # `return`/`let` supplies at the top level (item 268).
        field_types = ctx.record_field_types(type_name)
        # A record construction moves each field value into the struct. A
        # non-Copy bare variable used as a field value would therefore be
        # consumed here (E0382) if the caller still needs it afterward — e.g.
        # `sessions.append(id, Msg { content: answer })` then `return answer`
        # (roadmap item 101). `_by_value_arg` clones the reused non-Copy value
        # (sound: revl values are immutable), leaving Copy scalars and fresh
        # temporaries untouched. A fn-typed field is impossible here — it is an
        # escaping position the type layer already refuses (`_FN_TYPE_REFUSAL`).
        def _field_value(k, v):
            rendered = _by_value_arg(
                v, _render_expr(v, ctx, rename, field_types.get(k)), ctx)
            # A concrete value flowing INTO an erased `Any`/`Value` FIELD is the
            # same coercion a call argument gets: the field holds `cordis::Value`
            # and an `i64`/`String` does not implement `Into<Value>`, so
            # `{ v: 1 }` against a `v: Value` field was E0308 (issue #3019). A
            # generic record's field typed as its own parameter (`Cell[T].v`) is
            # a parameter, not the erased value, and must not be boxed.
            declared = field_types.get(k)
            if declared not in ctx.declaration_params(type_name):
                rendered = _coerce_any_arg(v, rendered, declared, ctx)
            if ctx.field_is_boxed(type_name, _ident(k, "record field")):
                # recursive struct field -> the struct holds `Box<T>` (E0072);
                # move the field value onto the heap to match.
                rendered = f"Box::new({rendered})"
            return rendered

        body = ", ".join(
            f"{_ident(k, 'record field')}: {_field_value(k, v)}"
            for k, v in fields
        )
        return f"{type_name} {{ {body} }}"

    if kind == "list":
        # A list literal MOVES each element into the `Vec`, so a reused non-Copy
        # element (`vec![root_]` with `root_` read again) must clone; a Copy or
        # single-use element goes through untouched.
        return ("vec![" + ", ".join(
            _by_value_reuse(item, _render_expr(item, ctx, rename), ctx)
            for item in node.get("items") or []) + "]")

    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map). rustc infers the map's
        # parameters from later use, so an empty literal is context-free.
        return "std::collections::HashMap::new()"

    if kind == "arrow":
        names = node.get("params") or []
        declared = node.get("param_types") or []
        params = []
        saved_types, saved_borrows = ctx.var_types, ctx.borrowed_params
        ctx.var_types = dict(saved_types)
        ctx.borrowed_params = saved_borrows - set(names)
        scope = {k: v for k, v in rename.items() if k not in names}
        try:
            for i, name in enumerate(names):
                ptype = declared[i] if i < len(declared) else None
                ctx.var_types[name] = ptype
                param = _ident(name, "arrow parameter")
                # Method resolution (e.g. checked_add) precedes call-site
                # inference. Preserve the frontend's concrete parameter types.
                if ptype and not _is_fn_type(ptype):
                    param += f": {_rust_type(ptype, ctx.types)}"
                params.append(param)
            body = _render_expr(node["body"], ctx, scope)
        finally:
            ctx.var_types, ctx.borrowed_params = saved_types, saved_borrows
        return f"move |{', '.join(params)}| {{ {body} }}"

    if kind == "len":
        target = _render_expr(node.get("target"), ctx, rename)
        # Via the helper trait: String::len is bytes, revl length is elements.
        return f"{target}.revl_length()"

    if kind == "builtin":
        target_node = node.get("target")
        target = _render_expr(target_node, ctx, rename)
        # item 437d: a `List` index receiver only needs a borrow — every
        # `Revl*Ops`/`Map` builtin below takes `&self` (or clones the receiver
        # itself), so the element `.clone()` the index read added is pure waste.
        place = _v3_strip_index_clone(target_node, target)
        if place is not None:
            target = place
        if target_node.get("kind") not in _ATOMIC_KINDS:
            target = f"({target})"
        arg_nodes = node.get("args") or []
        args = [_render_expr(a, ctx, rename) for a in arg_nodes]
        # `push`/`set` MOVE their non-Copy argument into the collection, so a
        # reused value must clone (`stack.revl_push(name)` then `name` again).
        # The borrow-arg builtins (`concat`/`indexOf`/... and the Map key
        # probes) take `&arg`, so they never move it and are left untouched.
        method = node.get("method")
        if method not in _BORROW_ARG_BUILTINS:
            args = [
                _by_value_reuse(a, r, ctx) for a, r in zip(arg_nodes, args)]
        else:
            # item 437d: these builtins take their argument BY REFERENCE
            # (`_v3_builtin` writes `&arg`, or `&key` for the Map probes), so an
            # index-read argument only needs a borrow — strip the element
            # `.clone()` the read added and let the `&` borrow the `Vec` place,
            # exactly as the receiver, the `==`/`!=` operand and the
            # interpolation-operand slots already do. Read-only in every case:
            # the helper-trait parameter (`&str`) and the Map key (`&K`) are
            # `&`-slots, so the borrowed element outlives the call.
            args = [
                _v3_strip_index_clone(a, r) or r
                for a, r in zip(arg_nodes, args)]
            if method == "indexOf" and arg_nodes:
                # A List `revl_index_of` needle is `&T` (`&String` for
                # `List[Str]`), not `&str`. Item 282 may have borrowed a
                # read-only `Str` param to `&str` (safe for the *string*
                # indexOf), but as a List needle that renders `&&str` (E0308),
                # so a borrowed `&str` arg is materialised to an owned `String`
                # here (`&s.to_string()` -> `&String`). An index read is not a
                # borrowed param, so it stripped above and never reaches here —
                # the two rewrites are disjoint.
                #
                # Every receiver not KNOWN to be a `Str` takes the rewrite: a
                # list literal types as bare `List` and a field or call may not
                # type at all, and each of those missed it (E0308 on
                # `let xs = ["a"]; xs.indexOf(s)`). On a `Str` receiver the
                # owned `String` would still coerce to the `&str` slot, so the
                # only cost of an unknown type is the allocation.
                recv_ty = _v3_infer_type(target_node, ctx)
                a0 = arg_nodes[0]
                if (recv_ty != "Str"
                        and isinstance(a0, dict) and a0.get("kind") in ("var", "name", "req")
                        and (a0.get("id") or a0.get("name")) in ctx.borrowed_params):
                    args[0] = f"{args[0]}.to_string()"
        view_ident = _var_ident(target_node)
        if view_ident in ctx.char_view_vars:
            view = ctx.char_view_vars[view_ident][0]
            if method in _STR_INDEX_BUILTINS:
                # item 277: O(1) code-point index through the threaded view
                # instead of `chars().nth(i)`'s front walk. Both panic OOB.
                elem = f"{view}[({args[0]}) as usize]"
                if method == "charAt":
                    return f"{{ {elem}.to_string() }}"
                return f"{{ {elem} as u32 as i64 }}"
            if method == "length":
                # item 333: O(1) length through the SAME view instead of
                # `revl_length`'s `chars().count()` full walk. The view is
                # `<param>.chars().collect()`, so `.len()` is that count
                # exactly. A positional scanner recomputes `source.length()`
                # once per token otherwise, an O(n) walk each, i.e. O(n^2).
                return f"({view}.len() as i64)"
            if method == "slice":
                # item 333: O(b-a) slice through the SAME view instead of
                # `revl_slice`'s `chars().skip(a)` front walk (O(a) per call,
                # O(n^2) across a token scan that slices at rising offsets).
                # Byte-identical to `revl_slice`: the same negative-from-the-end
                # normalisation then clamp over the same code points (#549).
                # `a`/`b` are bound once so a computed bound is evaluated exactly
                # as the trait call evaluated its arguments.
                return (f"{{ let _rsn = {view}.len() as i64; "
                        f"let _rsa = {{ let x = ({args[0]}) as i64; "
                        f"let x = if x < 0 {{ x + _rsn }} else {{ x }}; "
                        f"x.max(0).min(_rsn) }}; "
                        f"let _rsb = {{ let x = ({args[1]}) as i64; "
                        f"let x = if x < 0 {{ x + _rsn }} else {{ x }}; "
                        f"x.max(0).min(_rsn).max(_rsa) }}; "
                        f"{view}.iter().skip(_rsa as usize)"
                        f".take((_rsb - _rsa) as usize)"
                        f".collect::<String>() }}")
        borrowed_lits = _v3_borrowed_lit_args(method, target_node, arg_nodes, args, ctx)
        return _v3_builtin(method, target, args, node.get("recv"), borrowed_lits)

    if kind == "match":
        return _v3_match_expr(node, ctx, rename)

    if kind == "interp":
        return _v3_interp(node, ctx, rename)

    if kind in ("optfield", "optcall"):
        raise EmitError(
            f"optional chaining (`?.`) is not yet lowerable on the Rust tier "
            f"({kind!r}); unwrap with `match` or `??` for now"
        )

    if kind == "spawn":
        return _v3_spawn(node, ctx, rename)

    if kind == "instance-get":
        return _v3_instance_get(node, ctx, rename)

    raise EmitError(f"unsupported expression kind {kind!r} in Rust backend")


def _v3_spawn(node: dict, ctx: _V3Ctx, rename: dict[str, str]) -> str:
    """Lower an instance-parametric `spawn` acquisition (docs/design-v2-instances.md).

    `spawn` is the acquisition of a `let-effect` step, so this renders the
    expression the enclosing step wraps in `Arc::new(..)` and binds to the
    handle. It plugs the target *template* as a CHILD FIBER of the spawner —
    each key the template provides isolated into a FRESH LOCAL realm
    (`Context::isolate`, no label -> a distinct `Isolation` per spawn, so two
    instances never collide) — and returns a `RevlSpawnHandle` wrapping that
    fiber. cordis-rs registers the child fiber as a `ctx.plugin()` effect on
    the spawner's frame (registry.rs:501-512), so it is the spawner's own
    nested teardown scope: the safety net that stops an un-disposed instance
    outliving its spawner, while `handle.dispose()` reclaims it earlier.
    """
    target = node.get("component")
    if not isinstance(target, str) or not target.isidentifier():
        raise EmitError(f"bad spawn component {target!r}")
    ctx_expr = rename.get("ctx", "ctx")
    # Each provided key -> its own fresh local realm, applied at plug time (the
    # child fiber's Inject gate resolves against this isolated context, exactly
    # as `_revl_isolate_ctx` does for a statically composed realm placement).
    isolate_chain = ctx_expr
    for key in node.get("realms") or []:
        isolate_chain += f".isolate({_string(key)})"
    if ctx.spawn_target_has_config.get(target):
        cfg_ty = f"{_ident(target, 'component')}Config"
        fields = "".join(
            f"{_ident(k, 'config field')}: {_render_expr(v, ctx, rename)}, "
            for k, v in (node.get("config") or {}).items()
        )
        cfg_expr = f"{cfg_ty} {{ {fields}..Default::default() }}"
    else:
        cfg_expr = "()"
    plug_fn = _snake_fn(target)
    return (
        "{ let __revl_sctx = " + isolate_chain + "; "
        f"let __revl_fiber = __revl_sctx.plugin({plug_fn}(), {cfg_expr}); "
        "RevlSpawnHandle::new(__revl_fiber, __revl_sctx) }"
    )


def _v3_instance_get(node: dict, ctx: _V3Ctx, rename: dict[str, str]) -> str:
    """Lower the instance accessor `s.<key>` (docs/design-v2-instances.md).

    `s : Instance[C]` is a name bound to a `spawn` handle — the emitted
    `RevlSpawnHandle`, which stored the child's own isolated context (the same
    LOCAL realm the matching `spawn` isolated the provided key into). Reading
    `s.<key>` resolves `key` through THAT context, yielding this instance's
    provision and no other's: `RevlSpawnHandle::get` delegates to
    `Context::get_relaxed` (cordis-rs-0.6.2/src/context.rs:369), the
    realm-scoped read. Provisions are stored as `Box<dyn Service>` (the same
    boxing `ctx.provide`/`ctx.require` use), so the type argument mirrors a
    `require`, and the returned `Arc<Box<dyn Service>>` is directly method-
    callable — `s.<key>.method(..)` is the enclosing `call`/`field` node.

    Supervision-tree addressing holds because only the handle holder reaches
    that context: a sibling isolated into a different local realm, and the
    root, resolve `None` (the negative the scenario proves). `service` is the
    frozen inline typing result, so no re-derivation here. The two `expect`s
    are the crash-only contract for a read the frontend already proved sound —
    `key` is a provision of `C` (else a compile error, never emitted) and the
    instance is live when its spawner reads it."""
    handle = _render_expr(node.get("target"), ctx, rename)
    service = node.get("service")
    if not isinstance(service, str) or not service:
        raise EmitError(f"instance-get: bad frozen service type {service!r}")
    key = node.get("key")
    if not isinstance(key, str) or not key.isidentifier():
        raise EmitError(f"instance-get: bad key {key!r}")
    return (
        f"{handle}.get::<Box<dyn {_svc(service)}>>({_string(key)})"
        '.expect("revl: instance-get resolution failed")'
        '.expect("revl: instance provision absent")'
    )


# The total, value-returning division forms (docs/arithmetic.md): same
# rounding as the faulting operations, Err(reason) at a zero divisor.
_CHECKED_DIVS = ("checked_div_trunc", "checked_div_floor",
                 "checked_div_euclid", "checked_mod")
# The total arithmetic forms (docs/arithmetic.md): same value as `+ - *`
# where it fits, Err("revl: Int overflow") instead of panicking. Rust's own
# `i64::checked_*` family is exactly this operation, so it is the lowering.
_CHECKED_ARITH = ("checked_add", "checked_sub", "checked_mul")
_DIV_ZERO_MSG = "revl: division by zero"
_INT_OVERFLOW_MSG = "revl: Int overflow"
# The reason a `Map` subscript miss faults (issue #957), spelled identically on
# every tier so one guarantee does not read as five different bugs.
_MAP_MISS_MSG = "revl: map index: no entry for key"


def _v3_checked_arith(method: str, target: str, arg: str) -> str:
    """The total arithmetic forms (docs/arithmetic.md): `i64::checked_add` and
    friends answer `Option<i64>`, so the lowering is that native operation
    with `None` carried out as `Err`. The turbofish pins
    `Result<i64, String>` so the expression is context-free; the operands are
    bound once, since a block evaluates them exactly once."""
    return (f"{{ let a = ({target}); let b = ({arg}); "
            f'match a.{method}(b) {{ Some(v) => Ok::<i64, String>(v), '
            f'None => Err::<i64, String>("{_INT_OVERFLOW_MSG}".to_string()) }} }}')


def _v3_checked_div(method: str, target: str, arg: str) -> str:
    """The total forms (docs/arithmetic.md): same quotient as the faulting
    operation, but a zero divisor yields Err(reason) instead of panicking —
    `fail` is refused in a pure fn, so the error travels as a value. The
    turbofish pins Result<i64, String> so the expression is context-free;
    operands are bound once, since a block evaluates them exactly once."""
    ok = {
        "checked_div_trunc": "a / b",
        "checked_div_floor":
            "{ let q = a / b; if a % b != 0 && ((a < 0) != (b < 0)) { q - 1 } else { q } }",
        "checked_div_euclid": "a.div_euclid(b)",
        # `rem_euclid` computes `self % rhs` first, and `Int.MIN % -1`
        # overflows, so the -1 divisor is named: the Euclidean remainder
        # against |-1| = 1 is 0 for every dividend.
        "checked_mod": "if b == -1 { 0 } else { a.rem_euclid(b).abs() }",
    }[method]
    # A quotient of 2^63 (`Int.MIN / -1`) does not fit i64. Every other tier
    # answers Err("revl: Int overflow") here; rust's `/`, `div_euclid` and the
    # `a % b` inside the floor arm all PANIC on it instead, which defeats the
    # point of the total forms — a `checked_*` that can still fault is not
    # checked. `mod` is exempt: its answer at that divisor is 0, in range.
    overflow = "" if method == "checked_mod" else (
        'else if a == i64::MIN && b == -1 '
        '{ Err::<i64, String>("revl: Int overflow".to_string()) } ')
    return (f"{{ let a = ({target}); let b = ({arg}); "
            f'if b == 0 {{ Err::<i64, String>("{_DIV_ZERO_MSG}".to_string()) }} '
            f'{overflow}'
            f'else {{ Ok::<i64, String>({ok}) }} }}')


def _v3_borrowed_lit_args(method: str, target_node: object, arg_nodes: list,
                          args: list[str], ctx: "_V3Ctx") -> frozenset:
    """Rewrite `Str` literal arguments bound for a `&str` helper slot to the
    bare `&'static str`, in place, and answer the indexes rewritten (item 437b).

    `_v3_builtin` lowers these methods to a helper-trait call whose argument is
    declared `&str`, so `&String::from("lit")` allocated a whole String purely
    to take a reference to it: measured at 400,000 heap allocations against
    40,000 for the same four calls written by hand, and 1,235 sites in the
    emitted self-host compiler.

    Two of the six methods are overloaded on the receiver, and the List
    overloads take `&T` / `&Vec<T>` rather than `&str`:

    - `indexOf` on a `List[Str]` takes `&String`, and `List[Str].indexOf("a")`
      is legal revl, so the borrowed rendering needs the receiver to be
      certainly `Str`. An un-inferable receiver keeps the owned form.
    - `concat` on a `List[T]` takes `&Vec<T>`, which a `Str` literal argument
      can never be. So a `Str` literal in that slot already PROVES the `Str`
      overload and needs no receiver check of its own.

    The remaining four (`split`, `join`, `startsWith`, `endsWith`) have a single
    overload whose argument is `&str` on every receiver.
    """
    if method not in _STR_READONLY_ARG_BUILTINS:
        return frozenset()
    if method == "indexOf" and _v3_infer_type(target_node, ctx) != "Str":
        return frozenset()
    borrowed = set()
    for i, arg_node in enumerate(arg_nodes):
        lit = _v3_borrowed_str_lit(arg_node)
        if lit is not None:
            args[i] = lit
            borrowed.add(i)
    return frozenset(borrowed)


def _v3_builtin(method: str, target: str, args: list[str],
                recv: str | None = None,
                borrowed_lits: frozenset = frozenset()) -> str:
    """The stdlib surface (docs/stdlib-2.0.md), dispatched via the Revl*Ops
    helper traits so every (method, Str|List) pair from the spec table
    compiles — Rust resolves the receiver type statically. `recv` carries
    the receiver's static type only where the lowering must dispatch on it
    (`to_int`: the Int32 widen vs the Str parse). `borrowed_lits` names the
    argument indexes `_v3_borrowed_lit_args` already rendered as a bare
    `&'static str`, so the `&str` helper slots below hand them straight over
    instead of taking a second reference (item 437b)."""

    def ref(i: int) -> str:
        """An argument in a `&str` helper slot: already a `&'static str`, or
        borrowed here. `&&str` would coerce, but writing the `&` on a literal
        only leaves the reader a deref to resolve."""
        return args[i] if i in borrowed_lits else f"&{args[i]}"

    if method == "length":
        return f"{target}.revl_length()"
    if method == "push":
        return f"{target}.revl_push({args[0]})"
    if method == "concat":
        return f"{target}.revl_concat({ref(0)})"
    if method == "slice":
        return f"{target}.revl_slice({args[0]}, {args[1]})"
    if method == "charAt":
        return f"{{ {target}.chars().nth(({args[0]}) as usize).unwrap().to_string() }}"
    if method == "charCodeAt":
        return f"{{ {target}.chars().nth(({args[0]}) as usize).unwrap() as u32 as i64 }}"
    # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
    # the Unicode scalar at code-point index i. Same char-indexed lowering as
    # charCodeAt on this tier (the O(n)-per-access cost is item 277/282's
    # separate concern — byte-identical to charCodeAt's shape here).
    if method == "codepoint_at":
        return f"{{ {target}.chars().nth(({args[0]}) as usize).unwrap() as u32 as i64 }}"
    if method == "indexOf":
        return f"{target}.revl_index_of({ref(0)})"
    if method == "split":
        return f"{target}.revl_split({ref(0)})"
    if method == "join":
        return f"{target}.revl_join({ref(0)})"
    if method == "repeat":
        return f"{target}.revl_repeat({args[0]})"
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith):
    # `str::starts_with`/`ends_with` match on char-boundary patterns, so a
    # code-point prefix of a UTF-8 string is exactly a prefix here.
    if method == "startsWith":
        return f"{target}.revl_starts_with({ref(0)})"
    if method == "endsWith":
        return f"{target}.revl_ends_with({ref(0)})"
    # The Map value type (docs/stdlib-2.0.md §Map): a std HashMap, cloned on
    # write. Every revl value type derives Clone on this tier, so the copy
    # is total; `lookup` answers Option<V> (the tier's Opt) via cloned().
    if method == "set":
        return f"{{ let mut c = {target}.clone(); c.insert({args[0]}, {args[1]}); c }}"
    if method == "lookup":
        return f"{target}.get(&{args[0]}).cloned()"
    if method == "has":
        return f"{target}.contains_key(&{args[0]})"
    # The iteration/remove step (docs/stdlib-2.0.md §Map). String: Ord is
    # UTF-8 byte order — the canonical Str order on this tier. keys collects
    # into a Vec<String> (the List[Str] representation) and sorts a copy;
    # remove clones before deleting, so the receiver never mutates.
    if method == "size":
        return f"({target}.len() as i64)"
    if method == "keys":
        return (f"{{ let mut ks: std::vec::Vec<String> = "
                f"{target}.keys().cloned().collect(); ks.sort(); ks }}")
    if method == "remove":
        return f"{{ let mut c = {target}.clone(); c.remove(&{args[0]}); c }}"
    # Integer division and modulo (docs/arithmetic.md). Rust `/` already
    # truncates and carries div_euclid/rem_euclid in std (stable since 1.38);
    # div_floor is spelled out rather than using the much newer
    # `i64::div_floor`, so the emitted crate does not need a recent toolchain.
    # Int/Int32 width conversions (docs/arithmetic.md). Widening Int32 -> Int is
    # a lossless `as i64`; narrowing Int -> Int32 goes through `i32::try_from`,
    # which returns Err out of range — `.expect` turns that into the trap.
    # `to_int` is ALSO the Str parse (FR-9, docs/stdlib-2.0.md §Str.to_int):
    # `str::parse::<i64>` is total on the ASCII digits (leading `-` allowed)
    # and answers `Err` for empty/partial/`+` spellings AND out-of-i64-range
    # values, so `.ok()` is exactly the tier's `Opt[Int]`.
    if method == "to_int":
        if recv == "Str":
            # Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): the ASCII
            # digits with an optional leading `-`, NO leading `+`. Rust's
            # `str::parse::<i64>` accepts a leading `+` and answered `Some(7)`
            # for `"+7"` — the #549 divergence against py/ts/go/wasm, which all
            # answer `None`. Guard the `+` explicitly; every other spelling
            # rust rejects (empty/partial/out-of-range) already matches.
            return (f'{{ let _s = ({target}); '
                    f"if _s.starts_with('+') {{ None }} "
                    f"else {{ _s.parse::<i64>().ok() }} }}")
        return f"(({target}) as i64)"
    if method == "to_int32":
        return f'(i32::try_from({target}).expect("revl: Int32 overflow"))'
    if method == "div_trunc":
        return f"(({target}) / ({args[0]}))"
    if method == "div_floor":
        return (f"{{ let (a, b) = (({target}), ({args[0]})); let q = a / b; "
                f"if a % b != 0 && ((a < 0) != (b < 0)) {{ q - 1 }} else {{ q }} }}")
    if method == "div_euclid":
        return f"(({target}).div_euclid({args[0]}))"
    if method == "mod":
        # `i64::rem_euclid` computes `self % rhs` first, and `Int.MIN % -1`
        # overflows — so `Int.MIN.mod(-1)` PANICKED on rust where py/ts/go/java
        # all answer 0 (the Euclidean remainder against |−1| = 1 is always 0).
        # Name that divisor rather than letting the intermediate decide.
        return (f"{{ let (a, b) = (({target}), ({args[0]})); "
                f"if b == -1 {{ 0 }} else {{ a.rem_euclid(b).abs() }} }}")
    # The total arithmetic forms (docs/arithmetic.md): the native
    # `i64::checked_*` operation with the fault carried out as Err.
    if method in _CHECKED_ARITH:
        return _v3_checked_arith(method, target, args[0])
    # The total division forms (docs/arithmetic.md): same quotient as the
    # faulting operation, but a zero divisor yields Err(reason) instead of
    # panicking — `fail` is refused in a pure fn, so the error travels as a
    # value. The turbofish pins Result<i64, String> so the expression is
    # context-free; operands are bound once, since a block evaluates them
    # exactly once.
    if method in _CHECKED_DIVS:
        return _v3_checked_div(method, target, args[0])
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): i64::to_string
    # is exact decimal over the whole range, Int.MIN included, and String is
    # this tier's Str. A Float receiver (review item 12) renders through
    # revl_ftoa, the canonical ECMAScript Number::toString a `${aFloat}`
    # interpolation uses, so `x.to_str()` and `${x}` agree byte-for-byte
    # (f64::to_string prints Rust's `3`/`3.5`, which diverges from the tiers).
    if method == "to_str":
        if recv == "Float":
            return f"revl_ftoa({target})"
        return f"({target}).to_string()"
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char): a one-code-point Str for a Unicode scalar value, "" for
    # anything else. The receiver is bound once; `char::from_u32` refuses a
    # surrogate and anything above U+10FFFF, and the i64 range check keeps a
    # negative from wrapping into a valid u32.
    if method == "to_char":
        return (f"{{ let _cp: i64 = {target}; if _cp < 0 || _cp > 0x10FFFF "
                "{ String::new() } else { char::from_u32(_cp as u32)"
                ".map(|c| c.to_string()).unwrap_or_default() } }")
    # Single-character ASCII classification (item 233, docs/stdlib-2.0.md
    # §Str.is_alnum), mirroring the python backend's native forms
    # (backends/python/emit.py §is_digit/is_alpha/is_alnum/is_space). The
    # receiver is a `String` on this tier, so a `&str` view bound once (`_rc`)
    # drives ASCII code-point-order comparison: byte order on `str` IS
    # code-point order for ASCII, matching python's chained string comparison.
    # It stays total exactly as python's does: an empty receiver compares less
    # than `"0"`, so it is `false` rather than a fault, and multi-character
    # input (outside the per-character contract) never panics. Binding once is
    # correct even when the receiver has side effects, with no closure overhead.
    if method == "is_digit":
        return f'{{ let _rc: &str = &{target}; "0" <= _rc && _rc <= "9" }}'
    if method == "is_alpha":
        return (f'{{ let _rc: &str = &{target}; '
                f'("a" <= _rc && _rc <= "z") || ("A" <= _rc && _rc <= "Z") }}')
    if method == "is_alnum":
        return (f'{{ let _rc: &str = &{target}; '
                f'("0" <= _rc && _rc <= "9") || ("a" <= _rc && _rc <= "z") '
                f'|| ("A" <= _rc && _rc <= "Z") }}')
    # is_space: space, tab, LF, CR, equality with each element (python uses
    # tuple membership; a `str::contains` would wrongly match the empty
    # receiver, which is a substring of every string).
    if method == "is_space":
        return (f'{{ let _rc: &str = &{target}; '
                f'_rc == " " || _rc == "\\t" || _rc == "\\n" || _rc == "\\r" }}')
    # trim (issue #3361): both ends, over exactly the is_space set above. Not
    # `str::trim`, whose set is the Unicode White_Space class (#3265).
    if method == "trim":
        return (f"{{ let _rc: &str = &{target}; "
                f"_rc.trim_matches(&[' ', '\\t', '\\n', '\\r'][..]).to_string() }}")
    raise EmitError(f"unknown builtin method {method!r}")


def _stdlib_helper_traits() -> list[str]:
    """Emitted once per module when any builtin/len node is present.

    Parity notes: string positions are char-based (matching the Python
    backend, where str indexing is per code point); `revl_index_of` returns
    -1 when absent on both hosts; `revl_push`/`revl_concat` are persistent
    (docs/stdlib-2.0.md).
    """
    return [
        # Implemented for `str`, not `String`, so BOTH an owned `String` receiver
        # (via its deref to `str`) and a borrowed `&str` parameter (item 282)
        # reach the same read-only surface, and the arguments take `&str` so a
        # borrowed operand coerces in exactly as `&String` does.
        "trait RevlStrOps {",
        "    fn revl_length(&self) -> i64;",
        "    fn revl_slice(&self, a: i64, b: i64) -> String;",
        "    fn revl_index_of(&self, needle: &str) -> i64;",
        "    fn revl_concat(&self, other: &str) -> String;",
        "    fn revl_split(&self, sep: &str) -> Vec<String>;",
        "    fn revl_repeat(&self, n: i64) -> String;",
        "    fn revl_starts_with(&self, prefix: &str) -> bool;",
        "    fn revl_ends_with(&self, suffix: &str) -> bool;",
        "}",
        "impl RevlStrOps for str {",
        "    fn revl_length(&self) -> i64 { self.chars().count() as i64 }",
        "    fn revl_slice(&self, a: i64, b: i64) -> String {",
        "        // JS/Python slice: a negative bound counts from the end, then",
        "        // both bounds clamp into range (docs/stdlib-2.0.md §slice).",
        "        let n = self.chars().count() as i64;",
        "        let a2 = { let x = if a < 0 { a + n } else { a }; x.max(0).min(n) };",
        "        let b2 = { let x = if b < 0 { b + n } else { b }; x.max(0).min(n).max(a2) };",
        "        self.chars().skip(a2 as usize).take((b2 - a2) as usize).collect()",
        "    }",
        # `str::find` runs a two-way search over the bytes and allocates
        # nothing, where the previous body materialised BOTH operands as
        # `Vec<char>` on every call and then scanned in O(n*m) (item 437c).
        # `find` reports a BYTE offset and revl's contract is a CODEPOINT
        # index (docs/stdlib-2.0.md), so the prefix before the match is
        # counted. A byte offset from `find` always lands on a char
        # boundary, so the slice cannot panic. Same answer on every input:
        # an empty needle matches at 0, an absent needle is -1, and a
        # non-ASCII haystack yields the codepoint index.
        "    fn revl_index_of(&self, needle: &str) -> i64 {",
        "        match self.find(needle) {",
        "            Some(b) => self[..b].chars().count() as i64,",
        "            None => -1,",
        "        }",
        "    }",
        "    fn revl_concat(&self, other: &str) -> String { format!(\"{}{}\", self, other) }",
        "    fn revl_split(&self, sep: &str) -> Vec<String> {",
        "        if sep.is_empty() {",
        "            self.chars().map(|c| c.to_string()).collect()",
        "        } else {",
        "            self.split(sep).map(|s| s.to_string()).collect()",
        "        }",
        "    }",
        "    fn revl_repeat(&self, n: i64) -> String { self.repeat(n.max(0) as usize) }",
        "    fn revl_starts_with(&self, prefix: &str) -> bool { self.starts_with(prefix) }",
        "    fn revl_ends_with(&self, suffix: &str) -> bool { self.ends_with(suffix) }",
        "}",
        "trait RevlStrListOps {",
        "    fn revl_join(&self, sep: &str) -> String;",
        "}",
        "impl RevlStrListOps for Vec<String> {",
        "    fn revl_join(&self, sep: &str) -> String { self.join(sep) }",
        "}",
        "impl RevlStrListOps for [String] {",
        "    fn revl_join(&self, sep: &str) -> String { self.join(sep) }",
        "}",
        # `revl_index_of` is the ONE list op that needs `T: PartialEq` (it
        # compares elements), so it lives in its own trait; the size/copy ops
        # (`length`/`slice`/`concat`/`push`) require only `T: Clone`. Splitting
        # them lets a `Vec<Value>` (`cordis::Value` is `Clone` but NOT
        # `PartialEq`) still call `.revl_length()`/`.revl_slice()`/etc — the
        # self-host emitter's `List[Any]` case, which a single `T: Clone +
        # PartialEq` bound rejected outright (#106/#98).
        "trait RevlListOps<T> {",
        "    fn revl_length(&self) -> i64;",
        "    fn revl_slice(&self, a: i64, b: i64) -> Vec<T>;",
        "    fn revl_concat(&self, other: &Vec<T>) -> Vec<T>;",
        "    fn revl_push(&self, item: T) -> Vec<T>;",
        "}",
        "trait RevlListSearchOps<T> {",
        "    fn revl_index_of(&self, needle: &T) -> i64;",
        "}",
        "impl<T: Clone> RevlListOps<T> for Vec<T> {",
        "    fn revl_length(&self) -> i64 { self.len() as i64 }",
        "    fn revl_slice(&self, a: i64, b: i64) -> Vec<T> {",
        "        // JS/Python slice: a negative bound counts from the end, then",
        "        // both bounds clamp into range, never panic (docs §slice).",
        "        let len = self.len() as i64;",
        "        let a2 = { let x = if a < 0 { a + len } else { a }; x.max(0).min(len) as usize };",
        "        let b2 = { let x = if b < 0 { b + len } else { b }; (x.max(0).min(len) as usize).max(a2) };",
        "        self[a2..b2].to_vec()",
        "    }",
        "    fn revl_concat(&self, other: &Vec<T>) -> Vec<T> {",
        "        let mut _v = self.clone(); _v.extend(other.iter().cloned()); _v",
        "    }",
        "    fn revl_push(&self, item: T) -> Vec<T> {",
        "        let mut _v = self.clone(); _v.push(item); _v",
        "    }",
        "}",
        "impl<T: Clone + PartialEq> RevlListSearchOps<T> for Vec<T> {",
        "    fn revl_index_of(&self, needle: &T) -> i64 {",
        "        self.iter().position(|x| x == needle).map(|i| i as i64).unwrap_or(-1)",
        "    }",
        "}",
        "impl<T: Clone> RevlListOps<T> for [T] {",
        "    fn revl_length(&self) -> i64 { self.len() as i64 }",
        "    fn revl_slice(&self, a: i64, b: i64) -> Vec<T> {",
        "        // JS/Python slice: negative bounds count from the end (docs §slice).",
        "        let len = self.len() as i64;",
        "        let a2 = { let x = if a < 0 { a + len } else { a }; x.max(0).min(len) as usize };",
        "        let b2 = { let x = if b < 0 { b + len } else { b }; (x.max(0).min(len) as usize).max(a2) };",
        "        self[a2..b2].to_vec()",
        "    }",
        "    fn revl_concat(&self, other: &Vec<T>) -> Vec<T> { let mut out = self.to_vec(); out.extend(other.iter().cloned()); out }",
        "    fn revl_push(&self, item: T) -> Vec<T> { let mut out = self.to_vec(); out.push(item); out }",
        "}",
        "impl<T: Clone + PartialEq> RevlListSearchOps<T> for [T] {",
        "    fn revl_index_of(&self, needle: &T) -> i64 { self.iter().position(|x| x == needle).map_or(-1, |i| i as i64) }",
        "}",
        "",
    ]


def _v3_interp(node: dict, ctx: _V3Ctx, rename: dict[str, str] | None = None) -> str:
    parts = node.get("parts") or []
    format_parts: list[str] = []
    args: list[str] = []
    for kind, value in parts:
        if kind == "text":
            format_parts.append(value.replace("{", "{{").replace("}", "}}"))
        elif _v3_is_float(value):
            # A `Float` renders through the canonical ECMAScript form, not
            # Rust's `{}` (`format!("{}", 1e21)` is the full 22-digit expansion
            # and `-0.0` is `-0`); see docs/strings.md.
            format_parts.append("{}")
            args.append(f"revl_ftoa({_render_expr(value, ctx, rename)})")
        else:  # ["expr", ir_node]
            format_parts.append("{}")
            rendered = _render_expr(value, ctx, rename)
            # item 437d: a `format!` argument is borrowed by the macro, never
            # moved, so a `List` index read (or a field off one) in an
            # interpolation operand needs no owning `.clone()` — Rust auto-refs
            # the place for `Display`. Strip it as in the `==`/receiver slots.
            place = _v3_strip_index_clone(value, rendered)
            args.append(place if place is not None else rendered)
    joined = "".join(format_parts)
    if not args:
        return f"format!({_string(joined)})"
    return f"format!({_string(joined)}, {', '.join(args)})"


def _v3_match_expr(node: dict, ctx: _V3Ctx, rename: dict[str, str] | None = None) -> str:
    scrut_node = node.get("scrutinee")
    # A `match` consumes its scrutinee (a bound pattern moves the payload out),
    # so a reused non-Copy scrutinee must be cloned or every later use borrows a
    # moved value (E0382): `match recv { Var(n) => .. }` then `infer(recv)`. A
    # single-use scrutinee stays a move, byte-identical to before.
    scrutinee = _by_value_reuse(
        scrut_node, _render_expr(scrut_node, ctx, rename), ctx)
    arms = node.get("arms") or []
    lines = [f"match {scrutinee} {{"]
    for arm in arms:
        pattern = ctx.match_pattern(arm)
        body = _render_expr(arm.get("body"), ctx, rename)
        bind = arm.get("bind")
        # `bind == "_"` is a wildcarded payload (`Arrow(_) => ..`): the pattern
        # already renders as `Expr::Arrow(_)` via `match_pattern`, and there is
        # no name to reference in the body. `_` is not a value in Rust (E0425:
        # "in expressions, `_` can only be used on the left-hand side of an
        # assignment"), so it must never reach the unboxing `let` below or the
        # `*_` dereference this branch would otherwise emit.
        if bind and bind != "_" and (ctx.case_adt.get(arm.get("pattern")), arm.get("pattern")) \
                in ctx.boxed_cases:
            # The payload of a recursive case is `Box<Payload>` (E0072), so the
            # bind is a `Box`, not the payload. Unbox it up front (`let b = *b;`)
            # so the arm body reads the owned payload exactly as an unboxed
            # binding would -- no per-use deref, and byte-identical to the
            # non-recursive case (a non-boxed enum grows no such wrapper).
            b = _ident(bind, "match bind")
            body = f"{{ let {b} = *{b}; {body} }}"
        lines.append(f"    {pattern} => {body},")
    if not any(arm.get("pattern") == "_" for arm in arms):
        # lower.py has already checked exhaustiveness for known ADTs.
        lines.append("    _ => unreachable!(),")
    lines.append("}")
    return "\n".join(lines)



def _v3_let_pattern(node: dict, ctx: _V3Ctx, out: list[str], indent: int) -> None:
    pad = "    " * indent
    value = _render_expr(node.get("value"), ctx)
    pattern = node.get("pattern")
    names = [_ident(n, "binding") for n in node.get("names") or []]
    keyword = "let mut" if node.get("mutable") else "let"
    if pattern == "record":
        # The destructured value's type, when known, is target-type context for
        # a subset that several records admit (item 268).
        expected = _v3_infer_type(node.get("value"), ctx)
        type_name = ctx.record_type_for_names(node.get("names") or [], expected)
        fields = ", ".join(names)
        out.append(f"{pad}{keyword} {type_name} {{ {fields} }} = {value};")
    elif pattern == "list":
        tmp = f"_revl_list_{indent}_{len(out)}"
        out.append(f"{pad}let {tmp} = {value};")
        for index, name in enumerate(names):
            out.append(f"{pad}{keyword} {name} = {tmp}[{index}].clone();")
        rest = node.get("rest")
        if rest:
            out.append(f"{pad}{keyword} {_ident(rest, 'binding')} = {tmp}[{len(names)}..].to_vec();")
    else:
        raise EmitError(f"unsupported let_pattern kind {pattern!r}")


# The persistent-collection methods whose 2.0 lowering is a functional
# clone-then-mutate-then-return: `revl_push` (List) and Map `set`/`remove` each
# deep-copy the whole receiver, mutate the copy, and hand it back
# (docs/collections.md). When such a call is bound straight back to its OWN
# receiver -- `out = out.push(x)` -- the pre-image of `out` is overwritten and
# can never be read again, so the copy is pure waste. Item 284 rewrites that one
# shape to an in-place mutation, turning the self-host lexer's O(tokens^2)
# accumulator append (item 283: ~85% of the rust native gap, 12.1M allocs/pass)
# into O(1) amortised.
#
# Each entry renders the in-place statement from the receiver identifier and the
# already-rendered argument expressions. Only methods that resolve to a SINGLE
# receiver type are listed, so no receiver-type disambiguation is needed: `push`
# is List-only and `set`/`remove` are Map-only, whereas `concat` is defined on
# both Str and List and is deliberately left out (its receiver type is not known
# at this node). The in-place value equals the clone-then-return value: a discard
# of `HashMap::insert`/`remove`'s returned Option is the only difference, and the
# resulting collection is identical.
def _v3_inplace_persistent(method: str, recv: str, args: list[str],
                           recv_ty: str | None = None) -> str | None:
    if method == "push" and len(args) == 1:
        return f"{recv}.push({args[0]});"
    if method == "set" and len(args) == 2:
        return f"{recv}.insert({args[0]}, {args[1]});"
    if method == "remove" and len(args) == 1:
        return f"{recv}.remove(&{args[0]});"
    # item 437(a): `out = out.concat(x)`. Item 284 left `concat` out with the
    # note that "its receiver type is not known at this node", which is true of
    # a receiver in general and NOT true of the SELF-ASSIGN shape: the receiver
    # is the assignment target, a bare local, so `ctx.var_types` names it and
    # `recv_ty` carries the answer here. Both persistent lowerings have an exact
    # in-place equivalent, so the resulting value is identical:
    #   Str  `format!("{}{}", self, other)`                 -> `self.push_str(other)`
    #   List `{ let mut _v = self.clone();                   -> `self.extend(
    #          _v.extend(other.iter().cloned()); _v }`           other.iter().cloned())`
    # The measured gap is a complexity class, not a constant: the persistent
    # form copies the whole accumulator per iteration, so an n-step loop is
    # O(n^2) copies where the in-place form is O(n) amortised (729,599
    # allocations and 97.2 MB against 2,425 and 212 KB hand-written).
    if method == "concat" and len(args) == 1:
        if recv_ty == "Str":
            return f"{recv}.push_str({args[0]});"
        # `List` bare and `List[T]` both qualify: `_v3_infer_type` answers the
        # bare `List` for an empty-list `let` (`var out: List[Str] = []`), which
        # is the accumulator idiom this rewrite exists for, and `extend` does not
        # need the element type either way.
        if isinstance(recv_ty, str) and recv_ty.split("[", 1)[0].strip() == "List":
            return f"{recv}.extend(({args[0]}).iter().cloned());"
    return None


def _v3_mentions_name(node: object, name: str) -> bool:
    """Does `node` read the binding `name` anywhere inside it?

    The in-place rewrite turns a value the receiver is rebound over into a
    mutation OF the receiver, so an appended operand that reads the receiver
    (`out = out.concat(out)`, `s = s + s`) would take a shared borrow of a value
    already borrowed mutably (E0502) where the persistent form built a fresh
    value and compiled. It is a rare shape and the guard is cheap, so it is
    checked rather than reasoned away.
    """
    if isinstance(node, dict):
        if node.get("kind") in ("var", "name", "req"):
            if (node.get("name") or node.get("id")) == name:
                return True
        return any(_v3_mentions_name(v, name) for v in node.values())
    if isinstance(node, list):
        return any(_v3_mentions_name(v, name) for v in node)
    return False


def _v3_self_append_inplace(target_name, recv: str, value_node,
                            ctx: "_V3Ctx") -> str | None:
    """The in-place rewrite of a self-reassigned persistent append, or None.

    Fires only for `<v> = <v>.<persistent>(..)`: the assignment target and the
    call's receiver must name the SAME local, read as a bare variable. That is
    the one shape the rewrite can prove both dead and uniquely owned:

    * dead -- the call result rebinds the receiver over its own value, so the
      pre-image is unreachable after this statement; and
    * uniquely owned -- every persistent method borrows its receiver
      (`&self` / `self.clone()`), so a second *live* owner of that buffer could
      only arise from a by-value move of the receiver. Every such move the
      backend emits already clones the value first (`_by_value_arg`/
      `_by_value_tail`, record-field and closure captures), and a bare
      `let a = out` that then reuses `out` fails to compile today (E0382,
      moved-then-reused). So in exactly the cases that compile, the receiver is
      the sole owner and the in-place write yields the identical value.

    Restricted to a bare `var` receiver (what a plain-fn body produces) so no
    rename-map indirection can make the printed receiver differ from the target.

    Item 437(a) added the two remaining spellings of the same statement, both
    measured as O(n^2) copies: `out = out.concat(x)` (a `builtin` node, handled
    below and lowered by receiver type in `_v3_inplace_persistent`) and
    `s = s + p` (a `bin` node, which never reached this function at all and is
    handled first). The go tier's item-434 fix for the same defect needed a
    whole-body ownership analysis, `_v3_self_rebind_locals`, because a Go slice
    header aliases silently and nothing in the language would catch a second
    live owner. Rust needs none of it: a second live owner can only come from a
    move, rustc REFUSES a move-then-reuse (E0382), and every by-value move this
    backend emits clones first. So the uniqueness argument above is discharged
    by the borrow checker on the code that already compiles, and the fix stays
    the local rewrite item 437(a) proposed.
    """
    if not isinstance(value_node, dict):
        return None
    recv_ty = ctx.var_types.get(target_name)
    if value_node.get("kind") == "bin":
        return _v3_self_append_plus(target_name, recv, value_node, ctx)
    if value_node.get("kind") != "builtin":
        return None
    tgt = value_node.get("target")
    if not isinstance(tgt, dict) or tgt.get("kind") != "var":
        return None
    if tgt.get("name") != target_name:
        return None
    method = value_node.get("method")
    arg_nodes = value_node.get("args") or []
    rendered = [_render_expr(a, ctx) for a in arg_nodes]
    # `push`/`set` MOVE the appended value(s) into the collection, so a reused
    # non-Copy value (`amb = amb.push(cn)` with `cn` read again) must clone; the
    # receiver's own liveness is proven separately by this rewrite. `remove`
    # borrows its key (`&k`), so it is left untouched.
    if method in ("push", "set"):
        rendered = [
            _by_value_reuse(a, r, ctx) for a, r in zip(arg_nodes, rendered)]
    if method == "concat":
        if not arg_nodes or _v3_mentions_name(arg_nodes[0], target_name):
            return None
        if recv_ty is None and _v3_is_str(arg_nodes[0], ctx):
            # A receiver the emitter could not type, appending something that is
            # certainly a `Str`. `concat` on a `List[T]` takes a `List[T]`, so a
            # `Str` argument PROVES the `Str` overload and names the receiver
            # without needing `var_types` to have it. This is what the last ten
            # census sites are: a message accumulator seeded from an expression
            # the emitter cannot type, appending literals.
            recv_ty = "Str"
        if recv_ty == "Str":
            # `String::push_str` takes `&str`, so the appended operand is
            # borrowed exactly as every other `&str` slot is (item 437b). The
            # List arm needs no such wrapping: `x.iter().cloned()` already
            # borrows, so a reused operand is never moved and never cloned
            # whole.
            rendered = [_borrow_str_arg(arg_nodes[0], rendered[0], ctx)]
    return _v3_inplace_persistent(method, recv, rendered, recv_ty)


def _v3_self_append_plus(target_name, recv: str, value_node,
                         ctx: "_V3Ctx") -> str | None:
    """`s = s + p` in place, or None (item 437a).

    The `Str` spelling of the self-append never reached `_v3_inplace_persistent`
    at all: `+` is a `bin` node, lowered to `format!("{}{}", s, p)`, which builds
    a whole fresh `String` per iteration. Measured at 5,999 allocations and 84.3
    MB against 13 and 32 KB hand-written, the same O(n^2)-against-O(n) gap the
    `concat` spelling has.

    The liveness and uniqueness argument is `_v3_self_append_inplace`'s, verbatim
    and for the same reason: the assign rebinds the receiver over its own value.
    Only the APPEND direction qualifies, so the target must be the LEFT operand;
    `s = p + s` is a prepend, which `push_str` does not express.
    """
    if value_node.get("op") != "+":
        return None
    left, right = value_node.get("left"), value_node.get("right")
    if not isinstance(left, dict) or left.get("kind") != "var":
        return None
    if left.get("name") != target_name:
        return None
    # The same test the `+` lowering itself uses to pick `format!` over the
    # arithmetic path, so this fires on exactly the `+`s that build a String.
    if not (_v3_is_str(left, ctx) or _v3_is_str(right, ctx)):
        return None
    if _v3_mentions_name(right, target_name):
        return None
    return f"{recv}.push_str({_borrow_str_arg(right, _render_expr(right, ctx), ctx)});"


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


def _v3_dead_let_annotation(node: dict, ctx: _V3Ctx) -> str:
    """The type annotation of a `let` the body never reads nor assigns
    again, when its value alone does not fix one (issue #2497). rustc infers
    a `let`'s type from a later use; with none, a bare `None` is E0282, so
    it is typed `Option<Value>`, the erased type go gives it
    (`RevlOpt[any]`). A
    payload-less case of a generic variant (`let x = Nn`) is refused by name
    instead, as go refuses it: `Value` is no instantiation a later reader of
    the program would expect."""
    value = node.get("value")
    if not isinstance(value, dict):
        return ""
    if value.get("kind") == "var" and value.get("name") == "None":
        return ": Option<Value>"
    if value.get("kind") == "adt":
        _v3_refuse_unbound_case(value, node.get("name"), ctx)
    return ""


def _v3_refuse_unbound_case(value: dict, binding, ctx: _V3Ctx) -> None:
    """Refuse the construction of a generic variant's payload-less case whose
    type argument nothing pins (issue #2497): neither a flow target nor a
    payload, and no later read or assignment of the binding for rustc to
    infer one from. Same prefix as the go emitter's `_v3_refuse_unbound`; the
    tail names rustc's later-use inference, which Go does not have."""
    case = value.get("case")
    adt = ctx.case_adt.get(case)
    spec = ctx.types.get(adt) if adt else None
    params = list((spec or {}).get("params") or [])
    if not params or ctx.case_payload.get(case) is not None:
        return
    raise EmitError(
        f"variant case `{case}`: type '{adt}[{', '.join(params)}]' has no "
        f"type argument for {', '.join(params)} at this construction - "
        "neither its flow target nor its payload pins it, and nothing reads "
        f"`{binding}` later for rustc to infer one from; annotate the value "
        "or pass it where a typed parameter pins it")


def _v3_stmt(node: dict, ctx: _V3Ctx, out: list[str], indent: int, *, test_mode: bool = False) -> None:
    pad = "    " * indent
    step = node.get("step")
    raw_name = node.get("name")
    dead_binding = (ctx.read_counts.get(raw_name, 0) == 0
                    and raw_name not in ctx.assigned_names)

    if step in ("let", "assign"):
        name = _ident(node.get("name"), "binding")
        inferred = _v3_infer_type(node.get("value"), ctx)
        # A binding already carrying a declared type (a re-`assign`, or a `let`
        # over a typed local) is target-type context for a record-literal RHS
        # whose field-set is not unique (item 268).
        expected = ctx.var_types.get(node.get("name"))
        # item 284: a self-reassigned persistent append (`out = out.push(x)`)
        # lowers to an in-place mutation. Only an `assign` qualifies -- a `let`
        # introduces a NEW binding, so its RHS receiver is a different value that
        # stays live. The receiver type is unchanged, so `var_types` still holds.
        inplace = (_v3_self_append_inplace(node.get("name"), name,
                                           node.get("value"), ctx)
                   if step == "assign" else None)
        if inplace is not None:
            if inferred is not None:
                ctx.var_types[node.get("name")] = inferred
            out.append(f"{pad}{inplace}")
            return
        value = _render_expr(node.get("value"), ctx, expected=expected)
        # A `let`/`assign` whose RHS is a bare non-Copy binding MOVES it, so a
        # later read of that binding borrows a moved value (E0382):
        # `let mut rendered = base;` then `base.concat(..)`. This is the same
        # reuse shape a branch tail hits, so it clones under the same rule --
        # bare identifier, reused in the body, not known-Copy -- and a single-use
        # RHS stays a move (byte-identical to before).
        value = _by_value_tail(node.get("value"), value, ctx)
        if inferred is not None:
            ctx.var_types[node.get("name")] = inferred
        if step == "let":
            keyword = "let mut" if node.get("mutable") else "let"
            annot = ""
            # An empty `vec![]` gives rustc no element type; when the body's
            # pushes/aliases make it knowable, annotate so the accumulator idiom
            # (`let mut out = []; .. out = out.push(x)`) compiles (E0282).
            if _v3_is_empty_list(node.get("value")):
                elem = ctx.vec_elems.get(raw_name) or ("Unit" if dead_binding else None)
                if isinstance(elem, str):
                    annot = f": Vec<{_rust_type(elem, ctx.types)}>"
                elif raw_name not in ctx.vec_pinned:
                    # Nothing pushes into this binding, aliases it, declares
                    # its `List[T]`, or pins it from a later typed use, so
                    # rustc is left with `Vec<_>` and reports E0282 wherever a
                    # read does not carry an element type (`.length()`, `==`, a
                    # `for` iterable, a plain reload). Refuse by name rather
                    # than emit a module cargo rejects (issue #2911).
                    raise EmitError(
                        "an untyped empty list literal needs an element type: "
                        f"nothing pins `{raw_name} = []` - annotate it "
                        f"(`let {raw_name}: List[T] = []`) or push a typed "
                        "element into it (rustc reports E0282 otherwise)")
            elif (isinstance(node.get("value"), dict)
                    and node["value"].get("kind") == "list"
                    and node["value"].get("items")
                    and all(_v3_is_empty_list(item)
                            for item in node["value"]["items"])
                    and raw_name not in ctx.vec_pinned):
                # `let xs = [[]]` leaves the inner `vec![]` unconstrained too:
                # no sibling item carries a type for rustc to unify the empty
                # lists with (issue #2911).
                raise EmitError(
                    "an untyped nested empty list literal needs an element type: "
                    f"nothing pins `{raw_name} = [[]]` - annotate it "
                    f"(`let {raw_name}: List[List[T]] = []`) or push a typed "
                    "element into it (rustc reports E0282 otherwise)")
            elif dead_binding:
                annot = _v3_dead_let_annotation(node, ctx)
            out.append(f"{pad}{keyword} {name}{annot} = {value};")
        else:
            out.append(f"{pad}{name} = {value};")
    elif step == "return":
        if node.get("expr") is None:
            out.append(f"{pad}return;")
        else:
            saved_moves = ctx.return_moves
            ctx.return_moves = _return_move_names(node['expr'])
            try:
                rendered = _render_expr(node['expr'], ctx,
                                        expected=ctx.current_return)
            finally:
                ctx.return_moves = saved_moves
            # The RETURN half of the `Any`-boxing coercion (`_coerce_any_arg`):
            # a declared `-> Any` erases to the opaque `Value`, so returning a
            # concrete `Str`/`Int`/… from such a function is E0308 exactly as
            # passing one into a `Value` parameter was. Same wrap, same bound
            # scalar set, so the two positions agree.
            rendered = _coerce_any_arg(node['expr'], rendered,
                                       ctx.current_return, ctx)
            out.append(f"{pad}return {rendered};")
    elif step == "if":
        out.append(f"{pad}if {_render_expr(node['cond'], ctx)} {{")
        for child in node.get("then") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        if node.get("else"):
            out.append(f"{pad}}} else {{")
            for child in node["else"]:
                _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{pad}}}")
    elif step == "while":
        _guard_frame_neutral_loop(node.get("body"))
        out.append(f"{pad}while {_render_expr(node['cond'], ctx)} {{")
        for child in node.get("body") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{pad}}}")
    elif step == "for":
        _guard_frame_neutral_loop(node.get("body"))
        bind = _ident(node.get("bind"), "loop binding")
        # `for x in v` consumes `v` via `.into_iter()`; a reused non-Copy Vec
        # binding iterated twice (`for ln in lines { .. } .. for ln in lines`)
        # moves on the first loop, so it is cloned when reused (a single-use
        # iterable stays a move). Cloning the Vec keeps the loop binding owned, so
        # the body is unchanged -- unlike a `&v` borrow, which would retype `x`.
        # A reused binding that is nonetheless DEAD after the loop (built up
        # before it, read nowhere after) moves instead of cloning (item 437f):
        # the clone would copy the whole Vec — every String field included — only
        # to drop it, and the move is byte-for-byte the hand-written shape.
        if id(node) in ctx.movable_for_iterables:
            iterable = _render_expr(node["iterable"], ctx)
        else:
            iterable = _by_value_tail(
                node["iterable"], _render_expr(node["iterable"], ctx), ctx)
        iterable_type = _v3_infer_type(node["iterable"], ctx)
        element_type = _list_element_type(iterable_type)
        if element_type is not None:
            ctx.var_types[node.get("bind")] = element_type
        out.append(f"{pad}for {bind} in {iterable} {{")
        for child in node.get("body") or []:
            _v3_stmt(child, ctx, out, indent + 1, test_mode=test_mode)
        out.append(f"{pad}}}")
    elif step == "break":
        out.append(f"{pad}break;")
    elif step == "continue":
        out.append(f"{pad}continue;")
    elif step == "let_pattern":
        _v3_let_pattern(node, ctx, out, indent)
    elif step == "expr":
        out.append(f"{pad}let _ = {_render_expr(node['expr'], ctx)};")
    elif step == "assert":
        out.append(f"{pad}assert!({_render_expr(node['expr'], ctx)});")
    else:
        raise EmitError(f"unsupported fn statement step {step!r}")



def _inline_cycle_target(ftype: object, types: dict) -> str | None:
    """The bare user type a declared field/case type reaches with NO heap
    indirection in between, or ``None`` when the type cannot make its owner
    infinite-size.

    Rust stores `Vec<T>`/`HashMap<K, V>` payloads on the heap, so a `List[T]` or
    `Map[K, T]` field already breaks a containment cycle. `Option<T>` and
    `Result<T, E>` store their payload INLINE, so `Opt[Node]` is exactly as
    infinite as a bare `Node` field — the rust boxing pass used to count an edge
    only for a bare name (a KEY of `types`), so it saw no cycle in
    `type Node = { val: Str, next: Opt[Node] }` and emitted an infinite-size
    struct (issue #919, `cargo` E0072/E0391). A wrapper chain is unwrapped all
    the way down (`Opt[Opt[Node]]` is `Option<Option<Node>>`, still inline) and
    the first heap-backed wrapper on the way stops the walk: `Opt[List[Node]]`
    is `Option<Vec<Node>>` and is finite.

    Returns the RAW name as it appears in `types`, matching the keys of
    ``boxed_cases``/``boxed_fields``.
    """
    seen = 0
    while isinstance(ftype, str):
        generic = re.match(r"^(\w+)\[(.+)\]$", ftype)
        if not generic:
            # A bare name: direct containment exactly when it is a declared
            # type. (An unknown scalar/`Any` is not.)
            return ftype if ftype in types else None
        head, inner = generic.group(1), generic.group(2)
        if head == "Opt":
            ftype = inner.strip()
        elif head == "Result":
            # Both payloads are inline; an edge exists if EITHER one recurses.
            for part in _split_generic(inner):
                target = _inline_cycle_target(part, types)
                if target is not None:
                    return target
            return None
        else:
            # `List`/`Map`/anything else: heap-backed (or unknown), so no
            # infinite-size containment edge.
            return None
        seen += 1
        if seen > 64:  # a pathological `Opt[Opt[..]]` chain; give up safely
            return None
    return None


def _recursive_boxed_edges(types: dict) -> tuple[set, set]:
    """Return ``(boxed_cases, boxed_fields)`` — the enum-variant payload edges
    and record-field edges that must be ``Box``-indirected so a recursive ADT is
    finite-sized on the Rust tier (E0072), which also breaks the drop-check cycle
    those recursive types otherwise trigger (E0391).

    revl admits recursive datatypes (a self-host AST `Expr` whose cases carry
    per-case structs — `BinN`, `IfN`, ... — that again contain `Expr` fields).
    Rust requires a heap indirection on some edge of every containment *cycle* or
    the type has infinite size. `Vec`/`HashMap` ARE that indirection — their
    payload lives on the heap — but `Option`/`Result` are NOT: `Option<T>` and
    `Result<T, E>` store their payload INLINE, so an `Opt[T]` (or `Result[.., T]`)
    field is exactly as infinite as a bare `T` field (issue #919). Only the
    wrappers `_inline_cycle_target` rejects are the ones that cannot recurse. We
    break every cycle with the fewest boxes, preferring an ENUM-variant payload
    edge over a struct field: boxing an enum payload needs no read-site change (a
    field can be moved out of the box and the match arm unboxes it), whereas a
    boxed struct field forces a deref at every read (`_boxed_field_read`). Keys
    are the RAW type/member names (exactly as they appear in `types`), so the
    declaration site, the constructor, and the record literal all agree without
    threading the mangled idents.
    """
    adj: dict[str, list[tuple[str, str, str]]] = {}
    enum_edges: list[tuple[str, str, str]] = []   # (owner, case, target)
    field_edges: list[tuple[str, str, str]] = []  # (owner, field, target)
    for name, spec in types.items():
        edges: list[tuple[str, str, str]] = []
        if spec.get("kind") == "record":
            for field, ftype in (spec.get("fields") or {}).items():
                target = _inline_cycle_target(ftype, types)
                if target is not None:
                    edges.append(("field", field, target))
                    field_edges.append((name, field, target))
        elif spec.get("kind") == "variant":
            for case in spec.get("cases") or []:
                target = _inline_cycle_target(case.get("payload"), types)
                if target is not None:
                    edges.append(("case", case.get("name"), target))
                    enum_edges.append((name, case.get("name"), target))
        adj[name] = edges

    boxed_cases: set = set()
    boxed_fields: set = set()

    def reaches(start: str, goal: str) -> bool:
        """Can `goal` be reached from `start` in the graph with the
        already-boxed (now-indirected) edges removed?"""
        seen, stack = set(), [start]
        while stack:
            node = stack.pop()
            for kind, member, target in adj.get(node, []):
                if kind == "case" and (node, member) in boxed_cases:
                    continue
                if kind == "field" and (node, member) in boxed_fields:
                    continue
                if target == goal:
                    return True
                if target not in seen:
                    seen.add(target)
                    stack.append(target)
        return False

    # Greedy feedback-edge selection. An edge owner->target lies on a cycle iff
    # `target` can still reach `owner`; box the first such edge, preferring enum
    # payloads (in declaration order) over struct fields, then repeat until no
    # cycle remains. Each pass boxes at most one edge, so this terminates.
    changed = True
    while changed:
        changed = False
        for owner, case, target in enum_edges:
            if (owner, case) in boxed_cases:
                continue
            if reaches(target, owner):
                boxed_cases.add((owner, case))
                changed = True
                break
        if changed:
            continue
        for owner, field, target in field_edges:
            if (owner, field) in boxed_fields:
                continue
            if reaches(target, owner):
                boxed_fields.add((owner, field))
                changed = True
                break
    return boxed_cases, boxed_fields


# The derive set of a v3 record/variant. `PartialEq` is load-bearing (revl's
# equality is structural) and the serde pair is what lets a value cross the
# generated RPC bridge; an item that CONTAINS the opaque erased `Value` cannot
# derive any of the three (issue #3019).
_V3_DERIVES = "Clone, Debug, PartialEq, serde::Serialize, serde::Deserialize"
_V3_ERASED_DERIVES = "Clone, Debug"
_VALUE_WORD = re.compile(r"\bValue\b")
# The head of a surface type (`Map[Str, Int]`, `Inner`, `Mb[Int]`) and the
# bracketed argument list after it. Used to resolve a surface type STRUCTURALLY
# to the declarations it names.
_SURFACE_HEAD = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)")
_SURFACE_ARGS = re.compile(r"^\s*[A-Za-z_][A-Za-z0-9_]*\s*\[(.*)\]\s*$", re.S)


def _declaration_surfaces(spec: dict) -> list:
    """Every surface type a record field or variant payload names."""
    fields = spec.get("fields") or {}
    cases = spec.get("cases") or []
    surfaces = list(fields.values()) if isinstance(fields, dict) else []
    surfaces += [case["payload"] for case in cases
                 if isinstance(case, dict) and case.get("payload") is not None]
    return surfaces


def _surface_reaches_carrying(surface: object, carrying: set,
                              shadowed: frozenset) -> bool:
    """Whether a surface type NAMES a declaration that carries the erased value.

    Resolved structurally (a declared name, or the arguments of `Head[..]`)
    rather than by matching a rendered spelling: a user type named `HashMap`
    emits `HashMap`, and the `std::collections::HashMap<..>` an unrelated `Map`
    field renders must not be mistaken for it. `shadowed` is the declaration's
    own type parameters, which name a parameter, not a declaration.
    """
    text = surface.strip() if isinstance(surface, str) else ""
    head = _SURFACE_HEAD.match(text)
    name = head.group(1) if head else ""
    args = _SURFACE_ARGS.match(text)
    inner = _split_generic(args.group(1)) if args else []
    return ((name not in shadowed and name in carrying)
            or any(_surface_reaches_carrying(arg, carrying, shadowed)
                   for arg in inner))


def _value_carrying_types(types: dict) -> set:
    """The declared types whose emitted Rust item CONTAINS the opaque `Value`.

    `Value` (stdlib/value.rvl, docs/stdlib-value.md) and every surface type that
    erases to it (`Any`, an unknown name, `Row`, `Stream[..]`) is the tier's
    dynamic value: a `cordis::Value`, which implements `Clone` and `Debug` and
    nothing else. A record or variant containing one therefore cannot derive
    `PartialEq` or the serde traits, so `_emit_v3_types` reduces its derive set
    (#3019).

    Containment is transitive: a record holding a record holding a `Value` needs
    the same reduction, because the inner item no longer implements what the
    outer derive would require of it. The surfaces are rendered with the
    declaration's own type parameters in scope, so a field typed as a parameter
    (`Cell[T].v`) is not the erased value, even when a DECLARED type shares the
    parameter's name.
    """
    rendered: dict[str, list[str]] = {}
    shadowed: dict[str, frozenset] = {}
    for name, spec in types.items():
        params = spec.get("params") or []
        scope = (dict(types, **{p: {"kind": "param"} for p in params})
                 if params else types)
        rendered[name] = [
            _rust_type(surface, scope) for surface in _declaration_surfaces(spec)]
        shadowed[name] = frozenset(params)
    carrying = {name for name, spellings in rendered.items()
                if any(_VALUE_WORD.search(spelling) for spelling in spellings)}
    changed = True
    while changed:
        changed = False
        extra = {name for name, spec in types.items()
                 if name not in carrying
                 and any(_surface_reaches_carrying(surface, carrying, shadowed[name])
                         for surface in _declaration_surfaces(spec))}
        carrying |= extra
        changed = bool(extra)
    return carrying


def _emit_v3_types(types: dict) -> list[str]:
    # PartialEq is not decoration: revl has one equality and it is
    # structural (syntax-2.0 §3.4), so `{a: 1} == {a: 1}` must compile and
    # be true here as it is on python. Without the derive, rustc refuses
    # the comparison outright (E0369) and legal revl fails on this tier.
    out: list[str] = []
    boxed_cases, boxed_fields = _recursive_boxed_edges(types)
    # The erased dynamic value is the one exception (see
    # `_value_carrying_types`): `cordis::Value` has no PartialEq and no serde
    # impls, so an item containing one derives only what it supports rather than
    # emitting a crate rustc rejects (#3019).
    carrying = _value_carrying_types(types)
    # Two records with the IDENTICAL field->type shape are interchangeable in
    # revl (structural equality, item 268), so a value of one is admitted where
    # the other is declared -- `let one = [Bind {..}]` then `ArrowN { params:
    # one }` with `params: List[ParamN]`. Rust sees `Bind` and `ParamN` as
    # distinct nominal types (E0308), so the emitter designates ONE canonical
    # struct per shape (first in declaration order) and lowers its structural
    # twins to `pub type Twin = Canonical;`. The alias shares the canonical's
    # constructor, fields, derives and serde form, so every twin is one Rust
    # type and the two `Vec<_>`s unify. Distinct shapes (the common case, and the
    # whole checked-in corpus) get no alias, so output stays byte-identical there.
    canonical: dict[str, str] = {}   # raw record name -> canonical raw name
    _by_shape: dict[tuple, str] = {}
    for rn, sp in types.items():
        if sp.get("kind") == "record":
            shape = tuple(sorted((sp.get("fields") or {}).items()))
            canonical[rn] = _by_shape.setdefault(shape, rn)
    for raw_name, spec in types.items():
        name = _ident(raw_name, "type name")
        derives = _V3_ERASED_DERIVES if raw_name in carrying else _V3_DERIVES
        if spec.get("kind") == "record":
            twin = canonical.get(raw_name)
            if twin is not None and twin != raw_name:
                out.append(
                    f"pub type {name} = {_ident(twin, 'type name')};")
                out.append("")
                continue
            out.append(f"#[derive({derives})]")
            out.append(f"pub struct {name} {{")
            for field, ftype in (spec.get("fields") or {}).items():
                rendered = _rust_type(ftype, types)
                if (raw_name, field) in boxed_fields:
                    rendered = f"Box<{rendered}>"
                fname = _ident(field, "record field")
                if fname != field:
                    # `_mangle` renamed a field that collides with a Rust
                    # keyword (`box`, `move`, `gen`), but the WIRE key is the
                    # source field name on every tier (go pins it with a
                    # `json:"<revl-name>"` tag, py/ts write it bare), so serde is
                    # told the real key — without this a record round-trips under
                    # a name no other tier writes, and any `from_value` decode of
                    # the wire object faults on a field the schema just accepted.
                    out.append(
                        f'    #[serde(rename = "{field}")]'
                        if raw_name not in carrying
                        else "    // no serde derive: the item carries the erased `Value`")
                out.append(f"    {fname}: {rendered},")
            out.append("}")
        elif spec.get("kind") == "variant":
            out.append(f"#[derive({derives})]")
            out.append('#[serde(tag = "$kind", content = "$value")]'
                       if raw_name not in carrying
                       else "// no serde derive: the variant carries the erased `Value`")
            # issue #2471: a generic variant declares its type parameters, and
            # a payload naming one keeps it (`Jj(T)`), not the `Value` an
            # unknown name falls back to
            params = spec.get("params") or []
            scope = dict(types, **{p: {"kind": "param"} for p in params})
            generics = f"<{', '.join(_ident(p, 'type name') for p in params)}>" if params else ""
            out.append(f"pub enum {name}{generics} {{")
            for case in spec.get("cases") or []:
                cname = _ident(case.get("name"), "case name")
                payload = case.get("payload")
                if payload is None:
                    out.append(f"    {cname},")
                else:
                    rendered = _rust_type(payload, scope)
                    if (raw_name, case.get("name")) in boxed_cases:
                        rendered = f"Box<{rendered}>"
                    out.append(f"    {cname}({rendered}),")
            phantom = _rust_phantom_params(spec)
            if phantom:
                # issue #2471: a parameter no payload names (`type Ph[T] =
                # Aa | Bb`) is rejected by rustc (E0392); a hidden case that
                # carries it as PhantomData keeps `Ph::Aa` a plain unit case.
                # No value ever holds it, serde skips it, and every emitted
                # match already ends in `_ => unreachable!()`
                marker = ", ".join(_ident(p, "type name") for p in phantom)
                out.append("    #[doc(hidden)]")
                out.append("    #[serde(skip)]"
                           if raw_name not in carrying
                           else "    // no serde derive: the variant carries the erased `Value`")
                out.append(f"    __RevlPhantom(std::marker::PhantomData<fn() -> ({marker},)>),")
            out.append("}")
        else:
            raise EmitError(f"unsupported type kind {spec.get('kind')!r} for {name!r}")
        out.append("")
    return out


def _emit_v3_functions(functions: list, types: dict, externs: list,
                       analyses: "_V3Analyses | None" = None) -> list[str]:
    global _V3_FN_TPARAMS
    ctx = _V3Ctx(types, functions, externs, analyses=analyses)
    out: list[str] = []
    for fn in functions:
        name = _ident(fn.get("name"), "function name")
        # issue #2495: inside a generic function its type parameters are
        # types of their own, not the erased `Value`
        tparams = _v3_fn_type_params(fn, types)
        _V3_FN_TPARAMS = frozenset(tparams)
        ctx.var_types = {p.get("name"): p.get("type") for p in fn.get("params") or []}
        ctx.current_return = fn.get("returns")
        counts: dict[str, int] = {}
        _body_multi_use(fn.get("body") or [], counts)
        ctx.read_counts = counts
        ctx.assigned_names = _body_assigned_names(fn.get("body") or [])
        # The textual count, widened by the reads a LOOP repeats (#1157): a name
        # spelled once inside a `while`/`for` body is still consumed on every
        # iteration, so it is a reuse even though the count says one.
        ctx.multi_use = ({n for n, c in counts.items() if c > 1}
                         | _loop_repeated_reads(fn.get("body") or []))
        # `for` iterables that are dead after the loop and so move rather than
        # clone (item 437f). Computed from the same whole-body reference counts.
        ctx.movable_for_iterables = _movable_for_iterables(
            fn.get("body") or [], ctx.multi_use)
        # Element types for this fn's empty-`vec![]` locals, so the `let` can be
        # annotated `Vec<T>` (E0282). Computed before the body renders and after
        # `var_types` is seeded with the params it reads.
        ctx.vec_elems = _v3_empty_vec_elem_types(fn.get("body") or [], ctx)
        ctx.vec_pinned = _v3_pinned_empty_vecs(fn.get("body") or [], ctx)
        # A read-only `Str` param lowers to a borrowed `&str` (item 282): the
        # caller lends the string instead of cloning it. `_render_param_type`
        # spells the borrow, and `ctx.borrowed_params` tells the body renderer
        # the param is already a `&str`.
        borrow = ctx.fn_borrow.get(fn.get("name"), frozenset())
        param_list = fn.get("params") or []
        ctx.borrowed_params = {
            param_list[idx].get("name") for idx in borrow
        }
        list_borrow = ctx.fn_list_borrow.get(fn.get("name"), frozenset())
        ctx.borrowed_list_params = {
            param_list[idx].get("name") for idx in list_borrow
        }
        rendered_params = [
            f"{_ident(p.get('name'), 'parameter name')}: "
            f"{_render_param_type(idx in borrow or idx in list_borrow, p.get('type'), types)}"
            for idx, p in enumerate(param_list)
        ]
        # item 277: the `&[char]` view. A non-`pub` fn takes it as a synthetic
        # trailing parameter (the caller lends the one collect); a `pub` fn owns
        # the buffer, keeps its signature and collects once into a local.
        is_public = bool(fn.get("public"))
        ctx.char_view_vars = {}
        view_prologue: list[str] = []
        view_source = (ctx.fn_char_local if is_public else ctx.fn_char_view)
        for idx in view_source.get(fn.get("name")) or ():
            pname = param_list[idx].get("name")
            ident = _ident(pname, "parameter name")
            view_id = f"{ident}{_CHAR_VIEW_SUFFIX}"
            if is_public:
                ctx.char_view_vars[pname] = (view_id, f"&{view_id}")
                view_prologue.append(
                    f"    let {view_id}: std::vec::Vec<char> = "
                    f"{ident}.chars().collect();")
            else:
                ctx.char_view_vars[pname] = (view_id, view_id)
                rendered_params.append(f"{view_id}: &[char]")
        params = ", ".join(rendered_params)
        returns = _rust_type(fn.get("returns") or "Unit", types, position="return")
        visibility = "pub " if is_public else ""
        generics = _v3_fn_generics(fn, tparams, ctx)
        out.append(f"{visibility}fn {name}{generics}({params}) -> {returns} {{")
        out.extend(view_prologue)
        if not fn.get("body"):
            out.append("    todo!()")
        else:
            for stmt in fn["body"]:
                _v3_stmt(stmt, ctx, out, 1)
        out.append("}")
        out.append("")
        _V3_FN_TPARAMS = frozenset()
    return out


def _v3_walk_nodes(node):
    """Every dict reachable from `node` (lists and dict values), itself first."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _v3_walk_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _v3_walk_nodes(item)


def _v3_subst(surface, mapping: dict):
    """`surface` with each whole-word type parameter replaced from `mapping`."""
    if not (isinstance(surface, str) and mapping):
        return surface
    return _RUST_TYPE_WORD.sub(lambda m: mapping.get(m.group(0), m.group(0)), surface)


def _v3_unify(pattern, actual, params, bound: dict) -> None:
    """Bind the type parameters `pattern` mentions from the matching parts of
    `actual` (`List[T]` against `List[Int]` binds `T` to `Int`)."""
    if not (isinstance(pattern, str) and isinstance(actual, str)):
        return
    p, a = pattern.strip(), actual.strip()
    if p in params:
        if not bound.get(p):
            bound[p] = a
        return
    if "[" in p and p.endswith("]") and "[" in a and a.endswith("]") \
            and p[: p.index("[")] == a[: a.index("[")]:
        ps = _split_generic(p[p.index("[") + 1: -1])
        as_ = _split_generic(a[a.index("[") + 1: -1])
        if len(ps) == len(as_):
            for pi, ai in zip(ps, as_):
                _v3_unify(pi, ai, params, bound)


def _v3_generic_call(name, arg_nodes, ctx: "_V3Ctx", expected=None):
    """For a call to a generic function (issue #2495): the parameter types
    with each type parameter the arguments bind replaced by its binding, the
    binding itself, and the callee's type parameters; else None. A parameter
    nothing binds stays as spelled: rustc infers it from where the result
    flows. One the arguments leave unbound is then bound from `expected`, the
    type the result flows into (a `let` annotation, a parameter, a return),
    by unifying the declared return against it (issue #2545); that type is
    spelled in the caller's scope, so a `T` in it is the enclosing function's
    own type parameter."""
    tparams = ctx.fn_tparams.get(name) if name else None
    if not tparams:
        return None
    params = ctx.fn_param_types.get(name) or []
    bound: dict = {}
    for pattern, arg in zip(params, arg_nodes):
        actual = _v3_infer_type(arg, ctx)
        if isinstance(actual, str) and not any(
                w in tparams for w in _RUST_TYPE_WORD.findall(actual)):
            _v3_unify(pattern, actual, tparams, bound)
    if isinstance(expected, str) and any(t not in bound for t in tparams):
        _v3_unify(ctx.fn_returns.get(name), expected, tparams, bound)
    return [_v3_subst(p, bound) for p in params], bound, tparams


def _v3_return_only_tparams(name, ctx: "_V3Ctx") -> list:
    """The callee's type parameters no parameter mentions (`fn empty[T]() ->
    List[T]`): only the expected type can bind one. issue #2545"""
    tparams = ctx.fn_tparams.get(name) if name else None
    if not tparams:
        return []
    used = {w for p in ctx.fn_param_types.get(name) or [] if isinstance(p, str)
            for w in _RUST_TYPE_WORD.findall(p)}
    return [t for t in tparams if t not in used]


def _v3_turbofish(name, generic, ctx: "_V3Ctx") -> str:
    """`::<i64>` for a call whose callee has a type parameter only its return
    mentions, once the expected type binds it; else "" (issue #2545).

    rustc cannot infer such a parameter from a later use through a trait
    method (E0283), so the binding is written at the call; a parameter the
    arguments bind, or leave unbound, is `_`, which rustc infers as before.
    A return-only parameter nothing binds leaves the call as it was, and
    rustc still refuses it by name."""
    if generic is None:
        return ""
    only = _v3_return_only_tparams(name, ctx)
    bound, tparams = generic[1], generic[2]
    if not only or any(t not in bound for t in only):
        return ""
    return "::<" + ", ".join(
        _rust_type(bound[t], ctx.types) if t in only else "_"
        for t in tparams) + ">"


def _v3_arg_expected(callee_name, generic, idx: int, arg, ctx: "_V3Ctx"):
    """The type an argument flows into, handed to the argument only when it is
    a call with a return-only type parameter (issue #2545), so every other
    argument renders exactly as before. A slot still spelled with the outer
    callee's own unbound type parameter is no binding for the inner call."""
    if not (isinstance(arg, dict) and arg.get("kind") == "call"):
        return None
    inner = arg.get("callee") or {}
    if inner.get("kind") != "var" or not _v3_return_only_tparams(inner.get("name"), ctx):
        return None
    if callee_name not in ctx.fn_tparams:
        return None  # an extern's slot or a function value's: not a binding here
    params = generic[0] if generic is not None else ctx.fn_param_types.get(callee_name) or []
    slot = params[idx] if idx < len(params) else None
    outer = ctx.fn_tparams.get(callee_name) or []
    if not isinstance(slot, str) or any(
            w in outer for w in _RUST_TYPE_WORD.findall(slot)):
        return None
    return slot


def _v3_fn_generics(fn: dict, tparams: list[str], ctx: "_V3Ctx") -> str:
    """The `<T: Clone + PartialEq>` list of a generic function (issue #2495),
    empty for a function with no type parameter.

    `Clone` always: the body renderer clones a reused local or a by-value
    argument wherever the surface type is not a scalar, and every type a revl
    value lowers to is `Clone`. `PartialEq` only when the body compares two
    values with `==`/`!=` and one operand is typed by a type parameter."""
    if not tparams:
        return ""
    needs_eq = False
    for node in _v3_walk_nodes(fn.get("body") or []):
        if node.get("kind") == "bin" and node.get("op") in ("==", "!="):
            for side in (node.get("left"), node.get("right")):
                inferred = _v3_infer_type(side, ctx)
                if isinstance(inferred, str) and any(
                        w in tparams for w in _RUST_TYPE_WORD.findall(inferred)):
                    needs_eq = True
    bounds = "Clone + PartialEq" if needs_eq else "Clone"
    return "<" + ", ".join(f"{t}: {bounds}" for t in tparams) + ">"


# item 378 Stage 5: module-level config seam for document-global config externs.
# Mirrors the py tier's `_REVL_EXTERN_CONFIG` map + fail-loud
# `_revl_extern_config` helper: a mutable module-global config map (a
# `OnceLock<Mutex<..>>`, the safe-Rust equivalent of a plug-time mutable
# global), keyed by extern name, that a composition driver fills at plug time,
# and a lookup that PANICS, naming the extern, when a required (non-defaulted)
# field is absent, instead of handing the body an empty map that fails opaquely
# later. A defaults-only extern still resolves to its defaults driver-free.
#
# Rust has no dynamic value top-type with literal defaults (unlike ts `unknown`
# / go `any` / java `Object`), so the config map is `HashMap<String, String>`
# and a rust-bodied config extern is restricted to `Str` config fields
# (`_rust_extern_config_bind` refuses a non-Str field LOUDLY, redirecting to
# @py or option (c)). This covers the design's motivating case (provider
# identity is a string); a typed heterogeneous carrier is a separate value-
# carrier design step. Fully-qualified `std::` paths so the seam adds no `use`
# (which could duplicate the module's own imports). Emitted only when a config
# extern is present, so a no-config program is byte-identical.
_RUST_EXTERN_CONFIG_SCAFFOLD = [
    "fn _revl_extern_config_store() -> &'static std::sync::Mutex<",
    "    std::collections::HashMap<String, "
    "std::collections::HashMap<String, String>>,",
    "> {",
    "    static STORE: std::sync::OnceLock<",
    "        std::sync::Mutex<std::collections::HashMap<String, "
    "std::collections::HashMap<String, String>>>,",
    "    > = std::sync::OnceLock::new();",
    "    STORE.get_or_init(|| std::sync::Mutex::new("
    "std::collections::HashMap::new()))",
    "}",
    "",
    "#[allow(dead_code)]",
    "fn _revl_extern_config(",
    "    name: &str,",
    "    required: &[&str],",
    "    defaults: &[(&str, &str)],",
    ") -> std::collections::HashMap<String, String> {",
    "    let mut out: std::collections::HashMap<String, String> = "
    "std::collections::HashMap::new();",
    "    for (k, v) in defaults {",
    "        out.insert((*k).to_string(), (*v).to_string());",
    "    }",
    "    let store = _revl_extern_config_store().lock().unwrap();",
    "    match store.get(name) {",
    "        None => {",
    "            if !required.is_empty() {",
    "                panic!(",
    "                    \"config extern `{}` called before plug-time "
    "configuration was installed (required config: {}); configure it through "
    "the run driver's config seam\",",
    "                    name,",
    "                    required.join(\", \")",
    "                );",
    "            }",
    "        }",
    "        Some(cfg) => {",
    "            let missing: Vec<&str> = required",
    "                .iter()",
    "                .copied()",
    "                .filter(|f| !cfg.contains_key(*f))",
    "                .collect();",
    "            if !missing.is_empty() {",
    "                panic!(",
    "                    \"config extern `{}` called before plug-time "
    "configuration was installed (missing required config: {})\",",
    "                    name,",
    "                    missing.join(\", \")",
    "                );",
    "            }",
    "            for (k, v) in cfg {",
    "                out.insert(k.clone(), v.clone());",
    "            }",
    "        }",
    "    }",
    "    out",
    "}",
    "",
]


def _rust_extern_config_bind(ext: dict) -> str:
    """The `let _revl_config = ...` first-body line for a config extern, or None.
    `_revl_config` is a `HashMap<String, String>`; the verbatim @rs body reads a
    field as `_revl_config["field"]` (a `&String`). Refuses a non-`Str` config
    field LOUDLY: the rust map is string-valued, so a heterogeneous field has no
    faithful home on this tier yet."""
    schema = ext.get("config")
    if not schema:
        return None
    name = ext.get("name")
    for field in schema:
        if field.get("type") != "Str":
            raise EmitError(
                f"config extern `{name}`: field `{field.get('name')}` has type "
                f"`{field.get('type')}`, but the @rs config seam is string-valued "
                f"and supports only `Str` config fields today. Give this extern a "
                f"@py body, or use option (c) (a home component that `requires` "
                f"the service). See docs/design/378-sync-extern-service-reach.md.")
    required = [f["name"] for f in schema if f.get("default") is None]
    defaults = [(f["name"], f["default"]) for f in schema
                if f.get("default") is not None]
    req_lit = "&[%s]" % ", ".join(_string(f) for f in required)
    def_lit = "&[%s]" % ", ".join(
        f"({_string(k)}, {_string(v)})" for k, v in defaults)
    return (f"let _revl_config = _revl_extern_config("
            f"{_string(name)}, {req_lit}, {def_lit});")


def _service_emission(node, requires: dict):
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
                service if isinstance(service, str) else None)
    target = node.get("target")
    if "method" not in node or not isinstance(target, dict) \
            or target.get("kind") != "req":
        return None
    key = str(target.get("name") or "call")
    service = (requires or {}).get(key)
    return (key, str(node["method"]), service if isinstance(service, str) else None)


def _has_service_emits(node) -> bool:
    """Whether any `emit` in the components crosses through a service."""
    if isinstance(node, dict):
        if node.get("step") == "emit" and (
                _service_emission(node.get("expr"), {})
                or _service_emission(node.get("compensate"), {})):
            return True
        return any(_has_service_emits(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_service_emits(v) for v in node)
    return False


def _journal_service_emit(node, env, rendered: str) -> str:
    """In record mode, wrap a service emission so its start record is durable
    before the call and its outcome is written after (issue #2345). The result
    is still an expression, so every `let _ = ...;` site keeps its shape."""
    if not _RECORD_SINK:
        return rendered
    requires = getattr(env, "requires_raw", None)
    if requires is None:
        requires = (getattr(env, "component", None) or {}).get("requires") or {}
    desc = _service_emission(node, requires)
    if desc is None:
        return rendered
    key, method, service = desc
    svc = f"Some({_string(service)})" if service else "None"
    return (f"{{ let _revl_em = RevlEmission::start({_string(key)}, "
            f"{_string(method)}, {svc}); let _revl_v = {rendered}; "
            f"_revl_em.complete(); _revl_v }}")


def _is_emission_method(services: dict, service, method: str) -> bool:
    """Whether `service.method` is declared `emission` in the service table:
    a compensation through a service is journalled only then, as py's
    `_ServiceProxy` wraps only the service's `emission` methods."""
    spec = (((services or {}).get(service) or {}).get("methods") or {}).get(method)
    return bool(isinstance(spec, dict) and spec.get("emission"))


def _journal_service_comp(node, env, rendered: str) -> str:
    """A compensation through a service `emission` method, journalled like an
    `emit` (issue #2345); any other compensation is left as it is."""
    requires = getattr(env, "requires_raw", None) or {}
    desc = _service_emission(node, requires)
    if desc is None or not _is_emission_method(
            getattr(env, "services", None) or {}, desc[2], desc[1]):
        return rendered
    return _journal_service_emit(node, env, rendered)


def _journalled_emission(name: str, params: str, forward: str,
                         returns: str) -> tuple[list[str], str]:
    """Issue #2345: in record mode an `extern emission fn` is journalled before
    its body runs, as the py tier journals a host-extern emission
    (backends/python/replay.py, `Timeline.record_emission`). The declared name
    becomes a wrapper that writes the durable start record
    (`revl_record_emission_start`, which panics when the record cannot be made
    durable), calls the body under an inner name, then settles the record.
    Returns the wrapper lines and the inner name the body is emitted under."""
    inner = f"_revl_emission_{name}"
    return [
        f"fn {name}({params}) -> {returns} {{",
        f"    let _revl_em = RevlEmission::start({_string(name)}, "
        f"{_string(name)}, None);",
        f"    let _revl_out = {inner}({forward});",
        "    _revl_em.complete();",
        "    _revl_out",
        "}",
        "",
    ], inner


def _emit_v3_externs(externs: list, types: dict, journal: bool = False) -> list[str]:
    """`journal` (record mode with components, issue #2345) wraps each
    `extern emission fn` so its durable start record is written first."""
    out: list[str] = []
    # item 378 Stage 5: emit the config seam once, before the externs, when any
    # extern carries a config schema (byte-identical when none do).
    if any(ext.get("config") for ext in externs):
        out.extend(_RUST_EXTERN_CONFIG_SCAFFOLD)
    for ext in externs:
        name = _ident(ext.get("name"), "extern name")
        params = ", ".join(
            f"{_ident(p.get('name'), 'extern parameter name')}: "
            f"{_rust_type(p.get('type'), types, position='param')}"
            for p in ext.get("params") or []
        )
        returns = _rust_type(ext.get("returns") or "Unit", types, position="return")
        bodies = ext.get("bodies") or {}
        if "rs" not in bodies:
            raise EmitError(
                f"extern `{name}` has no @rs body — not portable to this backend "
                f"(available: {', '.join(sorted(bodies)) or 'none'})"
            )
        # item 421 F6, the origin end: `taint.py` strips the qualifier before
        # lowering, so `secret_return` is the only surviving record that this
        # extern's declared return was `Secret[T]`. The verbatim @rs body keeps
        # the declared name's signature under a private name and the public one
        # registers what it returns, so no call site changes.
        secret_return = bool(_SECRET_MODE and ext.get("secret_return"))
        if journal and ext.get("class") == "emission":
            wrapper, name = _journalled_emission(
                name, params,
                ", ".join(_ident(p.get("name"), "extern parameter name")
                          for p in ext.get("params") or []),
                returns)
            out.extend(wrapper)
        if secret_return:
            impl = f"_revl_secret_{name}"
            forward = ", ".join(_ident(p.get("name"), "extern parameter name")
                                for p in ext.get("params") or [])
            out.append(f"fn {name}({params}) -> {returns} {{")
            for line in _secret_result_lines(ext.get("returns"),
                                             f"{impl}({forward})", types):
                out.append(f"    {line}")
            out.append("}")
            out.append("")
            out.append(f"fn {impl}({params}) -> {returns} {{")
        else:
            out.append(f"fn {name}({params}) -> {returns} {{")
        # item 378 Stage 5: a config extern binds `_revl_config` as the first
        # body line; None for a no-config extern (byte-identical body splice).
        config_bind = _rust_extern_config_bind(ext)
        if config_bind:
            out.append("    " + config_bind)
        body = bodies["rs"].strip()
        if body:
            # #3162/#3166: refuse a body Rust reads as unbalanced, and split on
            # newlines only so a comment cannot become a statement.
            body_lines, check_host_body = _host_body_scanner()
            check_host_body("rs", body,
                            where=f"extern `{ext.get('name')}`", error=EmitError)
            for line in body_lines(body):
                out.append("    " + line)
        else:
            out.append("    // (empty @rs body)")
        out.append("}")
        out.append("")
    return out


def _emit_v3_tests(tests: list, types: dict, functions: list, externs: list,
                   analyses: "_V3Analyses | None" = None) -> list[str]:
    ctx = _V3Ctx(types, functions, externs, analyses=analyses)
    out: list[str] = []
    # A `#[test] fn <slug>` shares the module namespace with every top-level
    # `fn` and extern (both emit a bare `fn <name>`), so a test slug equal to a
    # function or extern name defines that name twice — rustc E0428 (#552 B7).
    # Seed the taken-name set with those emitted names so a colliding slug is
    # bumped (`slug_1`) exactly as a slug colliding with an earlier slug is.
    # Non-colliding programs are byte-identical: the seed only matters when a
    # slug actually equals one of these names.
    used: set[str] = {
        _ident(fn.get("name"), "function name") for fn in functions or []
    }
    used |= {
        _ident(ext.get("name"), "extern name") for ext in externs or []
    }
    for test in tests:
        if test.get("lifecycle"):
            # lifecycle tests are emitted by _emit_v3_lifecycle_tests — their
            # body is a script over a live composition, not pure statements
            continue
        base = _snake(test.get("name") or "test")
        base = re.sub(r"[^A-Za-z0-9_]", "_", base)
        if not base or base[0].isdigit():
            base = "test_" + base
        name = base
        counter = 0
        while name in used:
            counter += 1
            name = f"{base}_{counter}"
        used.add(name)
        out.append("#[test]")
        out.append(f"fn {name}() {{")
        if not test.get("body"):
            out.append("    // (empty test body)")
        else:
            # A test body is a function body: it gets the same per-fn analyses
            # `_emit_v3_functions` establishes, or the by-value rules run with
            # an EMPTY reuse set and every move is unconditional. `cargo check`
            # stops at the lib and never compiles `#[cfg(test)]`, so a test
            # body that moved a reused local was invisible to every oracle
            # (issue #1157); `--all-targets` is what sees it. Bindings are
            # per-test, so the type table is reset with them.
            ctx.var_types = {}
            counts: dict[str, int] = {}
            _body_multi_use(test["body"], counts)
            ctx.read_counts = counts
            ctx.assigned_names = _body_assigned_names(test["body"])
            ctx.multi_use = ({n for n, c in counts.items() if c > 1}
                             | _loop_repeated_reads(test["body"]))
            ctx.movable_for_iterables = _movable_for_iterables(
                test["body"], ctx.multi_use)
            ctx.vec_elems = _v3_empty_vec_elem_types(test["body"], ctx)
            ctx.vec_pinned = _v3_pinned_empty_vecs(test["body"], ctx)
            for stmt in test["body"]:
                _v3_stmt(stmt, ctx, out, 1, test_mode=True)
        out.append("}")
        out.append("")
    return out


def _emit_v3_lifecycle_tests(tests: list, types: dict, functions: list,
                             externs: list, services: dict,
                             components: list,
                             analyses: "_V3Analyses | None" = None) -> list[str]:
    """`lifecycle test` blocks (syntax-2.0 §7.1) as ``#[test]`` fns driving a
    live cordis-rs context.

    A lifecycle test is a script over a *live* composition: load components
    into a ``cordis::Context``, call through provision keys, unload them LIFO,
    and assert the runtime holds nothing afterwards. It lowers to the tier's
    native test idiom exactly the way a plain ``test`` block does (FR-5):
    ``#[test]`` fns that reuse the generated bridge plumbing — ``_revl_load``
    for loads, typed ``ctx.require`` calls through the service traits for
    calls — and prove ``assert no_residue`` with the same introspection the
    ``run --once`` driver uses (``registry().len() == 0`` and
    ``reflect().services().len() == 0``, docs/backend-ir.md R4).

    The lowerer checks the script statically (every key's provider must be
    loaded, G2 provision disjointness), so a refused call is a compile error
    before any of this runs; here the script becomes Rust.
    """
    if not services:
        raise EmitError(
            "a lifecycle test loads components and calls through provision "
            "keys, so it needs at least one service in the document to drive; "
            "this document declares none"
        )
    provided: dict[str, str] = {}
    for component in components:
        for key, service in (component.get("provides") or {}).items():
            provided[key] = service
    method_tables = {
        sname: (svc.get("methods") or {})
        for sname, svc in services.items()
    }
    ctx = _V3Ctx(types, functions, externs, components, analyses=analyses)
    out: list[str] = []
    used: set[str] = set()
    for test in tests:
        if not test.get("lifecycle"):
            continue
        # `where` is a plain Python label, RAW (not run through `_string`):
        # every use below feeds it straight into a single `_string(where +
        # suffix)` call at its own emission site, which is the one place that
        # is allowed to escape it. Rendering the name through `_string` here
        # too would double-escape it -- `_string`'s residual `\u{XXXX}` path
        # (still needed for the lone-surrogate/unprintable case; item 135,
        # finding #35) puts a literal backslash in its OWN output, and a
        # second `_string` call over that output re-escapes the backslash
        # itself (`\` -> `\\`), stranding `u{XXXX}` as literal, unescaped
        # text in the final string's runtime value -- which lands `{XXXX}`
        # right back in front of `format!`'s placeholder parser, the same
        # crash finding #35 reported for a printable em dash. Keeping this
        # one raw (`_string` called exactly once, at each downstream site)
        # closes that residual case without reopening the printable one.
        where = f'lifecycle test "{test["name"]}"'
        base = _snake(test.get("name") or "lifecycle")
        base = re.sub(r"[^A-Za-z0-9_]", "_", base)
        if not base or base[0].isdigit():
            base = "lifecycle_" + base
        name = f"revl_lifecycle_{base}"
        counter = 0
        while name in used:
            counter += 1
            name = f"revl_lifecycle_{base}_{counter}"
        used.add(name)
        out.append("#[test]")
        out.append(f"fn {name}() {{")
        out.append("    // drives the composition on a real cordis-rs context and")
        out.append("    // proves no residue after LIFO teardown (FR-5 / §7.1).")
        out.append("    let root = cordis::Context::new();")
        if _lifecycle_uses_advance(test):
            # item 112: the clock coeffect is a thread-local the cargo-test
            # thread pool may reuse across tests; reset it so this test's
            # `advance` steps start from t=0 and fire only its own timers,
            # independent of any earlier lifecycle test (mirrors the py tier's
            # `Clock.reset()`). Load happens below, so this test's timers survive.
            out.append("    revl_clock_reset();")
        if _JOURNAL_MODE:
            # issue #2009: the host-map journal is thread-local and
            # `cargo test` reuses threads, so reset it per test.
            out.append("    revl_journal_reset();")
        out.append("    let mut _revl_fibers: Vec<(&str, cordis::Fiber)> = Vec::new();")
        for step in test.get("body") or []:
            kind = step.get("step")
            if kind == "load":
                component = step["component"]
                snake = _snake(component)
                cfg = step.get("config") or {}
                cfg_items = ", ".join(
                    f"{_string(field)}: {_render_expr(value, ctx, {})}"
                    for field, value in cfg.items())
                out.append("    {")
                out.append("        let _cfg = serde_json::json!("
                           f'{{{_string(component)}: {{{cfg_items}}}}});')
                out.append(f'        let _f = _revl_load(&root, {_string(snake)}, &_cfg)'
                           f".expect({_string(where + ': load ' + component)});")
                out.append(f'        _f.try_wait().expect({_string(where + ": " + component + " did not reach ACTIVE (R2)")});')
                out.append(f"        _revl_fibers.push(({_string(snake)}, _f));")
                out.append("    }")
            elif kind == "unload":
                component = step["component"]
                snake = _snake(component)
                out.append(f'    if let Some(pos) = _revl_fibers.iter().position(|(n, _)| *n == {_string(snake)}) {{')
                out.append("        let (_, _f) = _revl_fibers.remove(pos);")
                out.append(f"        _f.dispose().expect({_string(where + ': unload ' + component)});")
                out.append("    }")
            elif kind == "call":
                key = step["key"]
                service = provided.get(key)
                if service is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: no provider for key {key!r}")
                method_name = _method_ident(step["method"])
                method = (method_tables.get(service) or {}).get(step["method"])
                if method is None:  # pragma: no cover — the lowerer rejects it
                    raise EmitError(f"{where}: unknown method {step['method']!r}")
                args = ", ".join(_render_expr(arg, ctx, {})
                                 for arg in step.get("args") or [])
                call = (f'root.require::<Box<dyn {_svc(service)}>>({_string(key)})'
                        f".expect({_string(where + ': ' + key + ' is ACTIVE (R2)')})"
                        f".{method_name}({args})")
                bind = step.get("bind")
                if bind is not None:
                    out.append(f"    let {_ident(bind, 'lifecycle binding')} = {call};")
                    if method.get("returns"):
                        ctx.var_types[bind] = method.get("returns")
                else:
                    out.append(f"    let _ = {call};")
            elif kind == "assert":
                out.append(f"    assert!({_render_expr(step['expr'], ctx, {})}, "
                           f"{_string(_escape_format_braces(where + ': assertion failed'))});")
            elif kind == "advance":
                # item 112 (rust half): drive the clock coeffect forward, firing
                # every timer that comes due (`revl_clock_advance`, item 99). A
                # firing is a deterministic timeline step, so a later `assert`
                # can observe the fired emissions — the rust mirror of the py/ts
                # `Clock.advance(ms)` (docs/time-coeffect.md §advance). The body
                # of a fired timer runs synchronously inside the advance loop, so
                # no settle step is needed on this tier.
                out.append(f"    let _ = revl_clock_advance({int(step['ms'])});")
            elif kind == "assert_no_residue":
                out.append("    // R4 + R1: the composition must leave the live runtime")
                out.append("    // holding nothing — no plugin, no provided service, no")
                out.append("    // unreleased host resource — the same checks the py")
                out.append("    // reference tier's `assert no_residue` performs and the")
                out.append("    // registry/reflect half of `revl run --once`.")
                out.append("    assert!(root.registry().len() == 0"
                           " && root.reflect().services().len() == 0"
                           " && REVL_LIVE_HOST_RESOURCES.with(|c| c.get()) == 0,")
                msg = where + ": residue \u2014 the host runtime still holds state (R4/R1)"
                out.append("            " + _string(_escape_format_braces(msg)) + ");")
                if _JOURNAL_MODE:
                    # issue #2009: the host-map half of R4. The R4/R1
                    # assert above only counts live host objects; this
                    # reads the journal for a bracketed write whose
                    # `undo` did not put the key back where it found it
                    # (py `NotReversed`, runtime.py:7412).
                    out.append(
                        "    let _revl_journal_misses = revl_journal_misses();")
                    jmsg = (_escape_format_braces(where + ": residue \u2014 ")
                            + "{} un-reversed host-map write(s) (R4): {}")
                    out.append(
                        "    assert!(_revl_journal_misses.is_empty(), "
                        + _string(jmsg)
                        + ", _revl_journal_misses.len(), "
                        + "_revl_journal_misses.join(\"; \"));")
            else:  # pragma: no cover — the lowerer emits nothing else
                raise EmitError(f"{where}: unknown lifecycle step {kind!r}")
        out.append("}")
        out.append("")
    return out



def _module_header(version: int) -> list[str]:
    allow = (
        "#![allow(dead_code, unused_variables)]"
        if version == 1
        else "#![allow(dead_code, unused_variables, unused_mut, unused_imports, unused_parens, unreachable_patterns)]"
    )
    return [
        f"//! Generated by the revl cordis-rs backend (ir_version {version}): do not edit.",
        f"//! Target: {CRATE} 0.6.x (docs.rs/cordis-rs).",
        allow,
        "",
        "use std::sync::Arc;",
        "use cordis::Value;",
        "",
    ]


def _needs_realm_helper(components: list) -> bool:
    return any(component.get("isolate") for component in components)


def _uses_spawn(components: list) -> bool:
    """True when any component acquires an instance via `spawn`."""
    for component in components:
        for step in component.get("body") or []:
            if (step.get("step") == "let-effect"
                    and (step.get("acquire") or {}).get("kind") == "spawn"):
                return True
    return False


def _uses_timer(components: list) -> bool:
    """True when any component body (or a nested `if` branch) arms a timer."""
    def walk(steps) -> bool:
        for step in steps or []:
            if step.get("step") == "timer":
                return True
            if step.get("step") == "if" and (
                    walk(step.get("then")) or walk(step.get("else"))):
                return True
        return False

    return any(walk(component.get("body")) for component in components)


def _lifecycle_uses_advance(test: dict) -> bool:
    """True iff a lifecycle test drives the clock coeffect (an `advance` step).

    An `advance`-using test needs `revl_clock_advance`/`revl_clock_reset` from
    the timer preamble even in the (degenerate) case where no loaded component
    arms a timer, so the preamble emission keys off this as well as `_uses_timer`
    (item 112)."""
    return any(step.get("step") == "advance" for step in test.get("body") or [])


def _tests_use_advance(tests: list) -> bool:
    return any(t.get("lifecycle") and _lifecycle_uses_advance(t)
               for t in tests or [])


def _revl_timer_preamble() -> list[str]:
    """The clock coeffect + timer scheduler (item 57), the rust mirror of
    backends/python/runtime.py's Clock/TimerHandle — deterministic tick-for-tick.

    Time moves only on `revl_clock_advance`, which fires due timers earliest
    first (ties by arm order) and re-arms `every` across the span, so a firing
    is a reproducible timeline step rather than a wall-clock race. Arming takes
    a live-resource slot (the same thread-local `REVL_LIVE_HOST_RESOURCES` a
    Pool/Map takes); cancel — and a spent `after` — returns it, so a leaked
    `every` timer surfaces through the exact R1 residue accounting an
    `assert no_residue` performs. Thread-local like that counter, so parallel
    `cargo test` threads never share a clock. A timer handle is just its
    serial (`u64`): the cancel closure the disposer stack holds captures only
    that, so it stays `Send` with no `Rc` escaping the arming thread."""
    return [
        "/// clock coeffect + timer scheduler (item 57, docs/time-coeffect.md):",
        "/// the rust mirror of backends/python/runtime.py's Clock/TimerHandle.",
        "struct RevlTimer {",
        "    serial: u64,",
        "    mode: &'static str, // \"every\" | \"after\"",
        "    interval_ms: i64,",
        "    body: std::rc::Rc<dyn Fn()>,",
        "    next_at: i64,",
        "    fired: u64,",
        "}",
        "",
        "/// How many of the most recent firings `revl_clock_firings` keeps",
        "/// (issue #3412, the python/ts `FIRINGS_CAP`). The log is a test aid; a",
        "/// host that runs for hours never reads it.",
        "pub const REVL_CLOCK_FIRINGS_CAP: usize = 1024;",
        "",
        "#[derive(Default)]",
        "struct RevlClock {",
        "    now: i64,",
        "    serial: u64,",
        "    timers: Vec<RevlTimer>, // live timers only, arm order",
        "    firings: std::collections::VecDeque<(u64, i64)>, // (timer serial, fired-at ms) in fire order",
        "}",
        "",
        "thread_local! {",
        "    static REVL_CLOCK: std::cell::RefCell<RevlClock> =",
        "        std::cell::RefCell::new(RevlClock::default());",
        "}",
        "",
        "fn revl_schedule(mode: &'static str, interval_ms: i64,",
        "                 body: std::rc::Rc<dyn Fn()>) -> u64 {",
        "    REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() + 1));",
        "    REVL_CLOCK.with(|c| {",
        "        let mut clock = c.borrow_mut();",
        "        clock.serial += 1;",
        "        let serial = clock.serial;",
        "        let next_at = clock.now + interval_ms;",
        "        clock.timers.push(RevlTimer {",
        "            serial, mode, interval_ms, body,",
        "            next_at, fired: 0,",
        "        });",
        "        serial",
        "    })",
        "}",
        "",
        "/// Arm a periodic timer against the clock coeffect (`every`).",
        "fn revl_schedule_every(interval_ms: i64, body: impl Fn() + 'static) -> u64 {",
        "    revl_schedule(\"every\", interval_ms, std::rc::Rc::new(body))",
        "}",
        "",
        "/// Arm a one-shot delayed timer against the clock coeffect (`after`).",
        "fn revl_schedule_after(interval_ms: i64, body: impl Fn() + 'static) -> u64 {",
        "    revl_schedule(\"after\", interval_ms, std::rc::Rc::new(body))",
        "}",
        "",
        "/// The schedule's inverse — idempotent, a no-op once the timer is spent.",
        "/// Running it on teardown returns the live-resource slot arming took, so",
        "/// the schedule leaves no residue. The clock holds a timer only while it",
        "/// is live (issue #3412): cancelling releases it and drops its body.",
        "fn revl_cancel(serial: u64) -> bool {",
        "    let released = REVL_CLOCK.with(|c| {",
        "        let mut clock = c.borrow_mut();",
        "        match clock.timers.iter().position(|t| t.serial == serial) {",
        "            Some(i) => {",
        "                clock.timers.remove(i);",
        "                true",
        "            }",
        "            None => false,",
        "        }",
        "    });",
        "    if released {",
        "        REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));",
        "    }",
        "    released",
        "}",
        "",
        "/// Advance logical time by `ms`, firing every timer that comes due —",
        "/// earliest first, ties broken by arm order — and re-arming `every`",
        "/// timers across the whole span. Returns the number of firings.",
        "pub fn revl_clock_advance(ms: i64) -> usize {",
        "    let target = REVL_CLOCK.with(|c| c.borrow().now) + ms;",
        "    let mut count = 0usize;",
        "    loop {",
        "        // pick the earliest-due live timer, advance the clock to it, and",
        "        // extract its body — all under one borrow that is dropped before",
        "        // the body runs (the body is emissions-only and never re-enters).",
        "        let step = REVL_CLOCK.with(|c| {",
        "            let mut clock = c.borrow_mut();",
        "            let mut pick: Option<usize> = None;",
        "            for i in 0..clock.timers.len() {",
        "                let t = &clock.timers[i];",
        "                if t.next_at > target {",
        "                    continue;",
        "                }",
        "                match pick {",
        "                    None => pick = Some(i),",
        "                    Some(j) => {",
        "                        let tj = &clock.timers[j];",
        "                        if t.next_at < tj.next_at",
        "                            || (t.next_at == tj.next_at && t.serial < tj.serial)",
        "                        {",
        "                            pick = Some(i);",
        "                        }",
        "                    }",
        "                }",
        "            }",
        "            let i = pick?;",
        "            clock.now = clock.timers[i].next_at;",
        "            if clock.timers[i].mode == \"every\" {",
        "                let iv = clock.timers[i].interval_ms;",
        "                clock.timers[i].next_at += iv;",
        "            }",
        "            clock.timers[i].fired += 1;",
        "            let serial = clock.timers[i].serial;",
        "            let now = clock.now;",
        "            if clock.firings.len() == REVL_CLOCK_FIRINGS_CAP {",
        "                clock.firings.pop_front();",
        "            }",
        "            clock.firings.push_back((serial, now));",
        "            let body = clock.timers[i].body.clone();",
        "            let mode = clock.timers[i].mode;",
        "            Some((serial, body, mode))",
        "        });",
        "        let (serial, body, mode) = match step {",
        "            Some(v) => v,",
        "            None => break,",
        "        };",
        "        body();",
        "        if mode == \"after\" {",
        "            // a one-shot is spent once it fires; release it from the clock and",
        "            // return its slot through the path cancel uses so the residue",
        "            // trace stays balanced and teardown's own revl_cancel is a clean",
        "            // no-op.",
        "            REVL_CLOCK.with(|c| c.borrow_mut().timers.retain(|t| t.serial != serial));",
        "            REVL_LIVE_HOST_RESOURCES.with(|c| c.set(c.get() - 1));",
        "        }",
        "        count += 1;",
        "    }",
        "    REVL_CLOCK.with(|c| c.borrow_mut().now = target);",
        "    count",
        "}",
        "",
        "/// Current logical time in ms.",
        "pub fn revl_clock_now() -> i64 {",
        "    REVL_CLOCK.with(|c| c.borrow().now)",
        "}",
        "",
        "/// Live timers — a teardown that abandons one leaves this > 0 (the",
        "/// countable no-orphaned-interval proof).",
        "pub fn revl_clock_pending() -> usize {",
        "    REVL_CLOCK.with(|c| c.borrow().timers.len())",
        "}",
        "",
        "/// Milliseconds from now until the earliest live timer is due, or `None`",
        "/// with no live timer. A host pumping `revl_clock_advance` from a real",
        "/// monotonic source sleeps this long, then advances by it.",
        "pub fn revl_clock_next_due() -> Option<i64> {",
        "    REVL_CLOCK.with(|c| {",
        "        let clock = c.borrow();",
        "        clock.timers.iter().map(|t| t.next_at).min().map(|at| at - clock.now)",
        "    })",
        "}",
        "",
        "/// The recorded firing log: (timer serial, fired-at ms) in fire order, the",
        "/// most recent `REVL_CLOCK_FIRINGS_CAP` firings only.",
        "pub fn revl_clock_firings() -> Vec<(u64, i64)> {",
        "    REVL_CLOCK.with(|c| c.borrow().firings.iter().cloned().collect())",
        "}",
        "",
        "/// Return the clock to time zero with no timers (call between scenarios).",
        "pub fn revl_clock_reset() {",
        "    REVL_CLOCK.with(|c| {",
        "        let mut clock = c.borrow_mut();",
        "        clock.now = 0;",
        "        clock.serial = 0;",
        "        clock.timers.clear();",
        "        clock.firings.clear();",
        "    });",
        "}",
        "",
    ]


def _revl_spawn_handle() -> list[str]:
    """The value a `spawn` acquisition binds: a live component instance, torn
    down by its own `.dispose()` (docs/design-v2-instances.md, phase 1).

    The instance is a CHILD FIBER of its spawner — its own nested teardown
    scope. `dispose()` unloads that fiber, running the instance's LIFO teardown
    NOW, independent of the spawner: a request-scoped instance is reclaimed
    when the request ends, never deferred to the component's teardown. Disposal
    is idempotent (a `Mutex<Option<Fiber>>` taken once), so the spawner's own
    inverse — and cordis-rs's `ctx.plugin()` parent-effect safety net — are
    harmless no-ops once the instance is already gone. `get` reads a provision
    the instance published in ITS local realm: only the holder of this handle
    (the spawner) can reach it; a sibling, isolated into a different local
    realm, cannot (supervision-tree addressing)."""
    return [
        "/// A live spawned-component instance (docs/design-v2-instances.md).",
        "pub struct RevlSpawnHandle {",
        "    fiber: std::sync::Mutex<Option<cordis::Fiber>>,",
        "    ctx: cordis::Context,",
        "}",
        "",
        "impl RevlSpawnHandle {",
        "    pub fn new(fiber: cordis::Fiber, ctx: cordis::Context) -> Self {",
        "        Self { fiber: std::sync::Mutex::new(Some(fiber)), ctx }",
        "    }",
        "    /// Unload the instance's fiber (its LIFO teardown). Idempotent.",
        "    pub fn dispose(&self) -> cordis::Result<()> {",
        "        let taken = self.fiber.lock().unwrap().take();",
        "        if let Some(fiber) = taken { fiber.dispose()?; }",
        "        Ok(())",
        "    }",
        "    /// Read a provision the instance published, in its own local realm.",
        "    pub fn get<T: Send + Sync + 'static>(&self, name: &str)",
        "        -> cordis::Result<Option<std::sync::Arc<T>>> {",
        "        self.ctx.get_relaxed::<T>(name)",
        "    }",
        "    /// The instance's fiber lifecycle state (Active while live).",
        "    pub fn state(&self) -> Option<cordis::FiberState> {",
        "        self.fiber.lock().unwrap().as_ref().map(|f| f.state())",
        "    }",
        "}",
        "",
    ]


def _revl_teardown_preamble() -> list[str]:
    """The three-entry-kind teardown loop's shared runtime substrate: item 243
    (`transactional`, witnessed) plus the unified two-phase abort
    (docs/design/teardown-contract.md), first-party on cordis-rs.

    cordis-rs disposes one fiber's registered effects in a SINGLE
    reverse-registration (LIFO) pass (`Fiber::dispose_effects`, upstream —
    not ours to change, fork+PR only), mixing every kind together: there is
    no second accumulator to plug a Phase-2 pass into. The contract
    anticipates exactly this shape ("The teardown algorithm"): a tier may
    implement the phase split "by having the compensation disposer enqueue
    itself when invoked during an abort unwind and draining the queue in a
    post-unwind hook". This is that hook, built entirely from cordis-rs's
    public API, no upstream change:

    * `RevlTeardown` is the per-activation accumulator: `committed` is the
      abort-vs-commit discriminator (py's `Frame._committed` — here flipped
      right before the emitted `apply` returns `Ok`, the same instant py's
      `Frame.drain` flips it: both mark "this activation is not unwinding,
      it succeeded"). `phase2` is the queue a compensation disposer feeds
      instead of running immediately.
    * The state rides on the fiber's own `Context`, via `Context::extend`/
      `metadata` (cordis-rs's typed per-context metadata slot), instead of a
      bespoke global registry — so a provide-method's stored `ctx` (the SAME
      fiber, looked up later when a method runs) recovers the identical
      instance. No global map, no manual lifecycle bookkeeping: it lives as
      long as the `Arc` clones that hold it, one of which is this same
      `Context`.
    * The FIRST effect registered in the whole activation is the phase-2
      drain hook (`revl_teardown_begin`'s own `ctx.effect` call, emitted
      before any user step). Because cordis-rs disposes LIFO, "registered
      first" means "disposed LAST" — after every bracket and transactional
      inverse in this activation has already run to completion. Phase 1
      finishing before Phase 2 starts falls out of registration order alone;
      no separate stack walk is needed.
    * A `transactional` disposer reads `committed` at DISPOSAL time (not
      registration time, which is unknowable until later) exactly like py's
      `_Transactional`: discharge (drop the witness, do nothing) on commit,
      replay the declared inverse on abort.
    * A `compensation` disposer reads `committed` too: discharge on commit
      (never runs — the forward emission is the deliverable), or on abort
      QUEUE itself onto `phase2` instead of running immediately — so every
      compensation the one LIFO pass encounters lands in the queue in
      reverse-registration order, i.e. already LIFO within itself, for free.
      `revl_drain_phase2` (run by the sentinel, last) then runs the queue in
      that order, honoring `REVL_COMPENSATION_BUDGET_MS` BETWEEN calls. rust
      has no in-call preemption of a synchronous compensation
      (teardown-contract.md, rust row: a compensation closure is not
      guaranteed `Send` to a helper thread, so even go's abandon-the-wait
      shape is unavailable) — `REVL_COMPENSATION_PER_CALL_MS` is read and
      carried for config-surface parity (the two env vars are read once, at
      activation, per the contract), but the between-call deadline is the
      only bound this tier can honor, exactly as specced.
    """
    return [
        "/// item 243 / docs/design/teardown-contract.md: the per-activation",
        "/// three-entry-kind teardown accumulator (transactional + compensation).",
        "/// See `_revl_teardown_preamble` in the emitter for the design.",
        "struct RevlTeardown {",
        "    committed: std::sync::atomic::AtomicBool,",
        "    phase2: std::sync::Mutex<Vec<RevlPendingCompensation>>,",
        "    budget_ms: u64,",
        "    #[allow(dead_code)] // read for config-surface parity; see the",
        "    // preamble docstring — rust has no in-call preemption to bound with it.",
        "    per_call_ms: u64,",
        "}",
        "",
        "struct RevlPendingCompensation {",
        "    label: String,",
        "    call: Box<dyn FnOnce() + Send>,",
        "}",
        "",
        "fn revl_compensation_budget_ms() -> u64 {",
        '    std::env::var("REVL_COMPENSATION_BUDGET_MS").ok()',
        "        .and_then(|v| v.parse::<u64>().ok())",
        "        .unwrap_or(5000)",
        "}",
        "",
        "fn revl_compensation_per_call_ms() -> u64 {",
        '    std::env::var("REVL_COMPENSATION_PER_CALL_MS").ok()',
        "        .and_then(|v| v.parse::<u64>().ok())",
        "        .unwrap_or(1000)",
        "}",
        "",
        "/// item 324: the out-of-band abort registry — the faithful mirror of the",
        "/// py runtime's `_FRAME_BY_CTX` + `_sole_frame`. A session-level reject",
        "/// (item 245's explicit commit/abort UX) runs OUTSIDE the fiber and must",
        "/// reach an already-activated component's `RevlTeardown` to clear",
        "/// `committed`, so its next unload REPLAYS the per-tool-call (and",
        "/// activation-body) transactional inverses instead of discharging them.",
        "/// The state itself lives on the fiber's (private) extended context, which",
        "/// no out-of-fiber caller can reach — cordis-rs's `Context::extend` derives",
        "/// a child whose metadata the parent/fiber context cannot see — so this",
        "/// weak, label-keyed registry is the reach-in seam. Weak so a disposed",
        "/// activation's teardown is collected normally; the registry never keeps",
        "/// one alive.",
        "#[allow(clippy::type_complexity)]",
        "static REVL_TEARDOWN_REGISTRY: std::sync::OnceLock<",
        "    std::sync::Mutex<Vec<(String, std::sync::Weak<RevlTeardown>)>>>",
        "    = std::sync::OnceLock::new();",
        "",
        "fn revl_teardown_registry()",
        "    -> &'static std::sync::Mutex<Vec<(String, std::sync::Weak<RevlTeardown>)>> {",
        "    REVL_TEARDOWN_REGISTRY.get_or_init(|| std::sync::Mutex::new(Vec::new()))",
        "}",
        "",
        "fn revl_teardown_remember(label: &str, state: &std::sync::Arc<RevlTeardown>) {",
        "    revl_teardown_registry().lock().unwrap()",
        "        .push((label.to_string(), std::sync::Arc::downgrade(state)));",
        "}",
        "",
        "/// Abort every live activation registered under `label`: clear `committed`",
        "/// so the next teardown REPLAYS its transactional inverses (py's",
        "/// `Frame.abort`). Idempotent; skips dead weak entries. The driver/harness",
        "/// calls this before unloading the fiber to reject the session's work.",
        "#[allow(dead_code)]",
        "fn revl_abort(label: &str) {",
        "    let registry = revl_teardown_registry().lock().unwrap();",
        "    for (entry_label, weak) in registry.iter() {",
        "        if entry_label == label {",
        "            if let Some(state) = weak.upgrade() {",
        "                state.committed.store(false, std::sync::atomic::Ordering::Release);",
        "            }",
        "        }",
        "    }",
        "}",
        "",
        "/// Register the phase-2 drain hook FIRST — so cordis-rs's LIFO dispose",
        "/// runs it LAST, after every bracket/transactional inverse — and return",
        "/// the shared accumulator plus a `Context` extended to carry it, so a",
        "/// provide-method on this same fiber can recover it later via",
        "/// `revl_teardown_of`.",
        "fn revl_teardown_begin(ctx: &cordis::Context, label: &str)",
        "    -> cordis::Result<(cordis::Context, std::sync::Arc<RevlTeardown>)> {",
        "    let state = std::sync::Arc::new(RevlTeardown {",
        "        committed: std::sync::atomic::AtomicBool::new(false),",
        "        phase2: std::sync::Mutex::new(Vec::new()),",
        "        budget_ms: revl_compensation_budget_ms(),",
        "        per_call_ms: revl_compensation_per_call_ms(),",
        "    });",
        '    let ctx = ctx.extend("_revl_teardown", state.clone());',
        "    revl_teardown_remember(label, &state);  // item 324: out-of-band abort reach-in",
        "    let sentinel = state.clone();",
        "    ctx.effect(label.to_string(), move || {",
        "        if !sentinel.committed.load(std::sync::atomic::Ordering::Acquire) {",
        "            revl_drain_phase2(&sentinel);",
        "        }",
        "        Ok(())",
        "    })?;",
        "    Ok((ctx, state))",
        "}",
        "",
        "/// A provide-method's own recovery of its activation's teardown state",
        "/// (`self.ctx` is the same fiber `revl_teardown_begin` extended).",
        "fn revl_teardown_of(ctx: &cordis::Context) -> std::sync::Arc<RevlTeardown> {",
        '    (*ctx.metadata::<std::sync::Arc<RevlTeardown>>("_revl_teardown")',
        "        .ok()",
        "        .flatten()",
        '        .expect("revl: teardown state missing — a compensated effect ran \\',
        '                outside an activation that registered one"))',
        "        .clone()",
        "}",
        "",
        "/// Phase 2: best-effort compensation replay, LIFO within itself (the",
        "/// queue already holds that order — see the preamble docstring), bounded",
        "/// by `REVL_COMPENSATION_BUDGET_MS` checked BETWEEN calls (rust has no",
        "/// in-call preemption of a synchronous compensation — see the rust row",
        "/// of docs/design/teardown-contract.md). A panicking compensation is",
        "/// caught (best-effort, never fails the abort) and logged; the loop",
        "/// continues to the next queued compensation either way.",
        "fn revl_drain_phase2(state: &RevlTeardown) {",
        "    let queued: Vec<RevlPendingCompensation> = {",
        "        let mut guard = state.phase2.lock().unwrap();",
        "        std::mem::take(&mut *guard)",
        "    };",
        "    if queued.is_empty() {",
        "        return;",
        "    }",
        "    let unbounded = state.budget_ms == 0;",
        "    let deadline = std::time::Instant::now()",
        "        + std::time::Duration::from_millis(state.budget_ms);",
        "    for pending in queued {",
        "        if !unbounded && std::time::Instant::now() >= deadline {",
        "            eprintln!(",
        '                "revl: compensation {:?} skipped (deadline-expired, budget={}ms)",',
        "                pending.label, state.budget_ms,",
        "            );",
        "            continue;",
        "        }",
        "        let label = pending.label;",
        "        let outcome = std::panic::catch_unwind(",
        "            std::panic::AssertUnwindSafe(pending.call));",
        "        if outcome.is_err() {",
        '            eprintln!("revl: compensation {:?} failed", label);',
        "        }",
        "    }",
        "}",
        "",
    ]


_REVL_UI_TRANSACTION = r'''// ---- the UI transaction unit (item 522 slice 3, issue #1369) ----
// The rust mirror of backends/python/runtime.py's `Frame.ui_transaction` and
// `declared_crossing`. A provide method that crosses a computer-use verb is
// one unit. The method holds its scope explicitly (`_revl_ui`) and runs its
// body under `catch_unwind`: every registration and every computer-use
// crossing in the body goes through the scope, so two concurrent calls on
// one activation never see each other's entries.
//
// The scope buffers what the call registers. A call that returns flushes the
// buffer onto the activation in registration order, as the same disposers a
// method body registers outside a unit. A unit whose call panics settles its
// own entries instead: Phase 1 replays its witnessed inverses newest first,
// Phase 2 runs its compensations newest first under the compensation budget,
// each caught and recorded, the run is recorded, and the panic resumes
// unchanged. The entries never reach the activation, so neither the clean
// unload after the failed call nor a later `revl_abort` runs them. A call
// scope (`settles` false) flushes on a panic too. Settling runs after the
// body's unwind has been caught, never inside a destructor, so a panicking
// compensation is caught like any other.

/// One compensation a settled unit ran: the crossing it offsets ("" for an
/// entry with no crossing), the compensation, and whether it panicked.
#[derive(Clone, Debug, PartialEq)]
pub struct RevlUiRan {
    pub step: String,
    pub compensation: String,
    pub failed: bool,
}

/// The record a settled unit leaves, the rust form of the py tier's
/// `Frame.ui_transaction_runs` entry.
#[derive(Clone, Debug, PartialEq)]
pub struct RevlUiRun {
    pub unit: String,
    pub failed_step: String,
    pub crossed: Vec<String>,
    pub error: String,
    pub ran: Vec<RevlUiRan>,
    pub replayed: Vec<String>,
}

/// A compensation a crossing or a statement registers in a scope.
struct RevlUiComp {
    label: &'static str,
    compensation: &'static str,
    call: Box<dyn FnOnce() + Send>,
}

enum RevlUiEntry {
    Witnessed { label: &'static str, undo: &'static str, replay: Box<dyn FnOnce() + Send> },
    Compensation { step: String, comp: RevlUiComp },
}

struct RevlUiScope {
    name: &'static str,
    settles: bool,
    crossed: std::cell::RefCell<Vec<String>>,
    failed_step: std::cell::RefCell<String>,
    entries: std::cell::RefCell<Vec<RevlUiEntry>>,
}

#[allow(clippy::type_complexity)]
static REVL_UI_RUNS: std::sync::OnceLock<
    std::sync::Mutex<Vec<(std::sync::Weak<RevlTeardown>, RevlUiRun)>>> = std::sync::OnceLock::new();

/// The runs the settled units of the live activations under `label` recorded,
/// oldest first. Read it while the activation is live.
#[allow(dead_code)]
pub fn revl_ui_transaction_runs(label: &str) -> Vec<RevlUiRun> {
    let live: Vec<std::sync::Arc<RevlTeardown>> = revl_teardown_registry().lock().unwrap()
        .iter()
        .filter(|(entry, _)| entry == label)
        .filter_map(|(_, weak)| weak.upgrade())
        .collect();
    let runs = REVL_UI_RUNS.get_or_init(|| std::sync::Mutex::new(Vec::new())).lock().unwrap();
    runs.iter()
        .filter(|(weak, _)| live.iter().any(|s| std::ptr::eq(weak.as_ptr(), std::sync::Arc::as_ptr(s))))
        .map(|(_, run)| run.clone())
        .collect()
}

fn revl_ui_record(ctx: &cordis::Context, run: RevlUiRun) {
    let state = revl_teardown_of(ctx);
    REVL_UI_RUNS.get_or_init(|| std::sync::Mutex::new(Vec::new())).lock().unwrap()
        .push((std::sync::Arc::downgrade(&state), run));
}

fn revl_panic_text(payload: &(dyn std::any::Any + Send)) -> String {
    if let Some(s) = payload.downcast_ref::<&str>() {
        return s.to_string();
    }
    if let Some(s) = payload.downcast_ref::<String>() {
        return s.clone();
    }
    String::from("panic")
}

/// A witnessed inverse parked on the activation, as a method body parks one
/// outside a unit: discharged on commit, replayed on abort.
fn revl_park_witnessed(ctx: &cordis::Context, label: &'static str, replay: Box<dyn FnOnce() + Send>) {
    let state = revl_teardown_of(ctx);
    let _ = ctx.effect(label, move || {
        if !state.committed.load(std::sync::atomic::Ordering::Acquire) {
            replay();
        }
        Ok(())
    });
}

/// A compensation parked on the activation: discharged on commit, queued for
/// Phase 2 on abort.
fn revl_park_compensation(ctx: &cordis::Context, comp: RevlUiComp) {
    let state = revl_teardown_of(ctx);
    let label = comp.label;
    let call = comp.call;
    let _ = ctx.effect(label, move || {
        if !state.committed.load(std::sync::atomic::Ordering::Acquire) {
            state.phase2.lock().unwrap().push(
                RevlPendingCompensation { label: label.to_string(), call });
        }
        Ok(())
    });
}

impl RevlUiScope {
    fn new(name: &'static str, settles: bool) -> Self {
        RevlUiScope {
            name,
            settles,
            crossed: std::cell::RefCell::new(Vec::new()),
            failed_step: std::cell::RefCell::new(String::new()),
            entries: std::cell::RefCell::new(Vec::new()),
        }
    }

    fn witnessed(&self, label: &'static str, undo: &'static str, replay: Box<dyn FnOnce() + Send>) {
        self.entries.borrow_mut().push(RevlUiEntry::Witnessed { label, undo, replay });
    }

    fn register(&self, step: &str, comp: Option<RevlUiComp>) {
        if let Some(comp) = comp {
            self.entries.borrow_mut().push(RevlUiEntry::Compensation { step: step.to_string(), comp });
        }
    }

    /// Close the scope over the body's outcome: the body's value, or the
    /// body's panic resumed after the unit settled.
    fn close<T>(self, ctx: &cordis::Context, outcome: std::thread::Result<T>) -> T {
        match outcome {
            Ok(value) => {
                self.flush(ctx);
                value
            }
            Err(payload) => {
                if self.settles {
                    self.settle(ctx, payload.as_ref());
                } else {
                    self.flush(ctx);
                }
                std::panic::resume_unwind(payload)
            }
        }
    }

    fn flush(self, ctx: &cordis::Context) {
        for entry in self.entries.into_inner() {
            match entry {
                RevlUiEntry::Witnessed { label, replay, .. } => revl_park_witnessed(ctx, label, replay),
                RevlUiEntry::Compensation { comp, .. } => revl_park_compensation(ctx, comp),
            }
        }
    }

    fn settle(self, ctx: &cordis::Context, payload: &(dyn std::any::Any + Send)) {
        let mut run = RevlUiRun {
            unit: self.name.to_string(),
            failed_step: self.failed_step.borrow().clone(),
            crossed: self.crossed.borrow().clone(),
            error: revl_panic_text(payload),
            ran: Vec::new(),
            replayed: Vec::new(),
        };
        let mut compensations = Vec::new();
        for entry in self.entries.into_inner().into_iter().rev() {
            match entry {
                RevlUiEntry::Witnessed { undo, replay, .. } => {
                    if std::panic::catch_unwind(std::panic::AssertUnwindSafe(replay)).is_err() {
                        eprintln!("revl: witnessed inverse {:?} failed", undo);
                    }
                    run.replayed.push(undo.to_string());
                }
                RevlUiEntry::Compensation { step, comp } => compensations.push((step, comp)),
            }
        }
        run.ran = revl_ui_compensate(compensations);
        revl_ui_record(ctx, run);
    }
}

/// The unit's Phase 2: its compensations, already newest first, bounded by
/// `REVL_COMPENSATION_BUDGET_MS` between calls as an abort's Phase 2 is.
fn revl_ui_compensate(compensations: Vec<(String, RevlUiComp)>) -> Vec<RevlUiRan> {
    let budget_ms = revl_compensation_budget_ms();
    let deadline = std::time::Instant::now() + std::time::Duration::from_millis(budget_ms);
    let mut ran = Vec::new();
    for (step, comp) in compensations {
        if budget_ms != 0 && std::time::Instant::now() >= deadline {
            eprintln!("revl: compensation {:?} skipped (deadline-expired, budget={}ms)",
                comp.label, budget_ms);
            continue;
        }
        let failed = std::panic::catch_unwind(std::panic::AssertUnwindSafe(comp.call)).is_err();
        if failed {
            eprintln!("revl: compensation {:?} failed", comp.label);
        }
        ran.push(RevlUiRan { step, compensation: comp.compensation.to_string(), failed });
    }
    ran
}

/// One computer-use crossing. It notes the crossing, and registers its
/// compensation after the call returns. A crossing that panics is the step
/// the call failed at, and still registers its own compensation: the panic
/// says the substrate could not confirm the effect, which is not knowing it
/// did not land.
fn revl_ui_cross<T>(scope: &RevlUiScope, step: &str, comp: Option<RevlUiComp>,
                    call: impl FnOnce() -> T) -> T {
    scope.crossed.borrow_mut().push(step.to_string());
    match std::panic::catch_unwind(std::panic::AssertUnwindSafe(call)) {
        Ok(value) => {
            scope.register(step, comp);
            value
        }
        Err(payload) => {
            if scope.failed_step.borrow().is_empty() {
                *scope.failed_step.borrow_mut() = step.to_string();
            }
            scope.register(step, comp);
            std::panic::resume_unwind(payload)
        }
    }
}
'''


def _ui_transaction_facts(ir: dict) -> tuple[dict, dict]:
    """Issue #1369 (item 522 slice 3): the computer-use externs of the
    document, by name, and the provide methods that run in a scope, as
    `{(component, key, method): "ui_transaction" | "call_scope"}`.

    The same derivation as the py, ts and go emitters, from
    `revl.ui_transaction`, the module `revl erase-report` prints the static
    run from, so the unit this tier settles is the unit the report describes.
    A method that crosses a computer-use verb is its UI transaction unit; one
    that only reaches such an extern gets a scope that never settles.
    FAIL-CLOSED: without the frontend, a document that declares a
    computer-use capability is refused rather than emitted with no unit. A
    document with none gets `({}, {})` and is emitted byte-identically."""
    roots = {str(cap).split(".", 1)[0]
             for ext in ir.get("externs") or []
             for cap in ext.get("capabilities") or []}
    if not roots & {"ui", "screen"}:
        return {}, {}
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
    names = {name for name, entry in index.items()
             if ui_family.reversibility(entry["token"]) is not None}
    if not names:
        return {}, {}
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
                elif _calls_any(method.get("body"), names):
                    scopes[key] = "call_scope"
    externs = {ext.get("name"): ext for ext in ir.get("externs") or []
               if ext.get("name") in names}
    return externs, scopes


def _calls_any(node, names: set) -> bool:
    """Whether *node* (any IR subtree) calls one of *names*."""
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in names:
            return True
        return any(_calls_any(value, names) for value in node.values())
    if isinstance(node, list):
        return any(_calls_any(item, names) for item in node)
    return False


def _component_ui_scoped(component: dict) -> bool:
    """Whether some provide method of *component* runs in a UI scope."""
    name = component.get("name")
    return any(key[0] == name for key in _UI_SCOPES)


def _ui_method_scope(env: "_Env", key: str, method: str):
    """`(unit name, settles)` for a provide method that runs in a UI scope, else None."""
    kind = _UI_SCOPES.get((env.name, key, method))
    if kind is None:
        return None
    return f"{key}.{method}", kind == "ui_transaction"


def _comp_name(node) -> str:
    """The compensation a node calls, by name, for the unit's run record."""
    if isinstance(node, dict):
        if node.get("kind") == "fn":
            return str(node.get("name"))
        if node.get("method"):
            return str(node.get("method"))
    return "compensate"


def _ui_comp(label: str, compensate_node, call: str) -> str:
    """The `Some(RevlUiComp {..})` a scope registers for one compensation."""
    return (f"Some(RevlUiComp {{ label: {_string(label)}, "
            f"compensation: {_string(_comp_name(compensate_node))}, "
            f"call: Box::new(move || {{ let _ = {call}; }}) }})")


def _ui_cross(ctx, node, call: str, comp: str) -> str:
    """A computer-use crossing inside a UI scope (issue #1369)."""
    return f"revl_ui_cross(&{ctx.ui_scope}, {_string(node.get('name'))}, {comp}, || {call})"


def _is_ui_crossing(node, ctx) -> bool:
    return (bool(getattr(ctx, "ui_scope", None)) and isinstance(node, dict)
            and node.get("kind") == "fn" and node.get("name") in _UI_EXTERNS)


def _revl_record_preamble() -> list[str]:
    """item 322 Slice 2: the durable WAL recording sink — the rust host
    recording channel, the faithful mirror of backends/go/emit.py's
    `_RECORD_PREAMBLE`.

    A witnessed transactional step, in record mode, writes the re-issuable
    inverse's discharge-descriptor to a host-visible WAL file (`$REVL_WAL`) and
    fsyncs it (`File::sync_all`) BEFORE the emitting call returns, so a crash
    before commit still leaves the inverse re-issuable from the log alone —
    exactly the write-ahead discipline the py tier uses and the go tier
    mirrors. The JSONL schema is byte-for-byte the py one src/revl/wal.py
    documents (`header` / `discharge-descriptor` / `discharge` /
    `activation-complete`), read back by the tier-agnostic core with no py
    backend on the path.

    Gated: emitted only in record mode (`emit(ir, record=True)` /
    `emit.py --record`). Unset `REVL_WAL` makes every recording call a no-op, so
    the runtime is inert unless a host opts in; the whole preamble is absent when
    record mode is off, so every existing golden emits byte-identically.

    Direct-file-write, same mechanism as go (rust has a real filesystem). The
    sink is a process-global opened once (`OnceLock`) from `REVL_WAL`, stamping
    the header at open; the seq counter and committed-seq list live on it behind
    a `Mutex`, matching go's `revlWAL{mu, f, seq, seqs}`."""
    guarantee = (
        "the WAL records each committed effect's step identity, boundary "
        "classification and inverse DESCRIPTOR (not its closure). On restart, "
        "recovery runs the reconstructible boundary inverses newest-first (LIFO); "
        "in-process inverses are moot (their captured memory died with the "
        "process) and closure-only boundary inverses are reported as residue, "
        "never silently claimed to have run."
    )
    return [
        "// ---- durable WAL recording sink (item 322 Slice 2, the rust host recording channel) ----",
        "",
        "/// The single sentence recovery is allowed to claim, written verbatim into",
        "/// every WAL header — byte-identical to src/revl/wal.py's `WAL_GUARANTEE`.",
        f"const REVL_WAL_GUARANTEE: &str = {_string(guarantee)};",
        "",
        "/// The process's durable append-only log. One line per record, JSON,",
        "/// flushed + fsync'd (`sync_all`) before the call that wrote it returns —",
        "/// the write-ahead discipline the py tier uses, so a record a caller saw",
        "/// acknowledged is on disk before the effect it describes is allowed to",
        "/// matter. Mirrors the go tier's `revlWAL`. A failed write or fsync is",
        "/// fatal (issue #2345): the process stops instead of running on with a",
        "/// record that never became durable. `REVL_WAL_ALLOW_UNSYNCED=1` is the",
        "/// explicit opt-out for a target that cannot fsync; it is stamped into the",
        "/// log itself.",
        "struct RevlWal {",
        "    file: std::fs::File,",
        "    seq: u64,",
        "    seqs: Vec<u64>,",
        "    unsynced: bool,",
        "}",
        "",
        "impl RevlWal {",
        "    /// Append one record and fsync it. Any failure panics; only the visible",
        "    /// `REVL_WAL_ALLOW_UNSYNCED` opt-out lets a failed fsync through.",
        "    fn write(&mut self, rec: &serde_json::Value) {",
        "        use std::io::Write;",
        "        let mut line = serde_json::to_string(rec)",
        '            .unwrap_or_else(|e| panic!("revl: write-ahead log record could not be encoded: {e}"));',
        "        line.push('\\n');",
        "        let start = self.file.metadata().map(|m| m.len()).ok();",
        "        if let Err(e) = self.file.write_all(line.as_bytes()) {",
        "            self.cut(start);",
        '            panic!("revl: write-ahead log write failed: {e}");',
        "        }",
        "        if let Err(e) = self.file.sync_all() {",
        "            if !self.unsynced {",
        "                self.cut(start);",
        '                panic!("revl: write-ahead log fsync failed: {e}");',
        "            }",
        "        }",
        "    }",
        "",
        "    /// Drop a record whose write or fsync failed (issue #2345), as the py",
        "    /// WriteAheadLog and the wasm drain do, so recovery reads it as absent,",
        "    /// then fsync the cut so a power loss cannot bring it back. Best effort:",
        "    /// the caller panics either way, and on a target that refused the",
        "    /// record's fsync this fsync fails too.",
        "    fn cut(&mut self, start: Option<u64>) {",
        "        if let Some(start) = start {",
        "            if self.file.set_len(start).is_ok() {",
        "                let _ = self.file.sync_all();",
        "            }",
        "        }",
        "    }",
        "}",
        "",
        "static REVL_WAL_SINK: std::sync::OnceLock<Option<std::sync::Mutex<RevlWal>>>",
        "    = std::sync::OnceLock::new();",
        "",
        "/// Wire the sink to `REVL_WAL` (unset -> no-op recording) and stamp the",
        "/// header the first time it is touched. Opened append-only so a producer",
        "/// process writes one continuous log.",
        "fn revl_wal_sink() -> Option<&'static std::sync::Mutex<RevlWal>> {",
        "    REVL_WAL_SINK",
        "        .get_or_init(|| {",
        '            let path = match std::env::var("REVL_WAL") {',
        "                Ok(p) if !p.is_empty() => p,",
        "                _ => return None,",
        "            };",
        "            let file = match std::fs::OpenOptions::new()",
        "                .create(true).write(true).append(true).open(&path)",
        "            {",
        "                Ok(f) => f,",
        '                Err(e) => panic!("revl: cannot open the write-ahead log REVL_WAL: {e}"),',
        "            };",
        '            let unsynced = std::env::var("REVL_WAL_ALLOW_UNSYNCED").ok().as_deref() == Some("1");',
        "            let mut wal = RevlWal { file, seq: 0, seqs: Vec::new(), unsynced };",
        "            let mut header = serde_json::json!({",
        '                "record": "header", "walVersion": 1, "generation": 1,',
        '                "guarantee": REVL_WAL_GUARANTEE,',
        "            });",
        "            if unsynced {",
        '                eprintln!("warning: REVL_WAL_ALLOW_UNSYNCED=1 disables the WAL fsync guarantee");',
        '                header["durability"] = serde_json::json!("unsynced-opt-out");',
        "            }",
        "            wal.write(&header);",
        "            if unsynced {",
        '                wal.write(&serde_json::json!({ "record": "durability-opt-out", "fromSeq": 0 }));',
        "            }",
        "            Some(std::sync::Mutex::new(wal))",
        "        })",
        "        .as_ref()",
        "}",
        "",
        "/// Append one witnessed transactional inverse's discharge-descriptor: the",
        "/// re-issuable named call `{receiver, method, args}` recover replays LIFO to",
        "/// undo the mutation, plus the forward `origin` it reverses. Fsync'd before",
        "/// it returns, so a crash after this call still leaves the inverse",
        "/// re-issuable from the log alone. No-op when `REVL_WAL` is unset.",
        "pub fn revl_record_transactional(receiver: &str, method: &str, args: Vec<String>) {",
        # item 421 F6: the WAL is a plaintext file at rest. A descriptor
        # argument is a stringified witness, so in secret mode it reads through
        # the registry before it is written; outside it the line is absent and
        # the record is byte-identical to before.
        *(["    let args: Vec<String> = args.into_iter().map(revl_redact_text).collect();"]
          if _SECRET_MODE else []),
        "    if let Some(sink) = revl_wal_sink() {",
        "        let mut wal = sink.lock().unwrap();",
        "        let seq = wal.seq;",
        "        wal.seq += 1;",
        "        wal.seqs.push(seq);",
        '        let call = serde_json::json!({ "receiver": receiver, "method": method, "args": args });',
        "        wal.write(&serde_json::json!({",
        '            "record": "discharge-descriptor", "seq": seq, "entry": "transactional",',
        '            "call": call, "origin": call, "witness": serde_json::Value::Null,',
        '            "idempotency": serde_json::Value::Null,',
        "        }));",
        "    }",
        "}",
        "",
        "/// Journal one host-extern emission BEFORE its body runs (issue #2345), the",
        "/// record the py tier writes for the same crossing: an `effect` of kind",
        "/// `emission`, one-way, no inverse. Fsync'd before it returns, and a failed",
        "/// fsync panics, so the host body never runs unless its start record is on",
        "/// disk. Returns the record's seq, or `None` when `REVL_WAL` is unset.",
        "pub fn revl_record_emission_start(key: &str, method: &str, service: Option<&str>) -> Option<u64> {",
        "    let label = if key == method { key.to_string() } else { format!(\"{}.{}\", key, method) };",
        "    let sink = revl_wal_sink()?;",
        "    let mut wal = sink.lock().unwrap();",
        "    let seq = wal.seq;",
        "    wal.seq += 1;",
        "    wal.write(&serde_json::json!({",
        '        "record": "effect", "seq": seq, "component": serde_json::Value::Null,',
        '        "stepIndex": serde_json::Value::Null, "kind": "emission", "label": label,',
        '        "site": serde_json::Value::Null, "source": serde_json::Value::Null,',
        '        "origin": {},',
        '        "boundary": { "class": "emission", "referent": "process-crossing",',
        '            "compensated": false, "detail": { "key": key, "method": method,',
        '            "service": service, "args": [] } },',
        '        "inverse": { "reconstructible": false,',
        '            "reason": "an emission is a one-way crossing; it has no inverse" },',
        "    }));",
        "    Some(seq)",
        "}",
        "",
        "/// Settle a journalled emission once its body returned. A body that panics",
        "/// is settled as `emission-failed` by `RevlEmission`'s drop instead.",
        "pub fn revl_record_emission_outcome(seq: Option<u64>, outcome: &str) {",
        "    if let (Some(seq), Some(sink)) = (seq, revl_wal_sink()) {",
        "        let mut wal = sink.lock().unwrap();",
        '        wal.write(&serde_json::json!({ "record": outcome, "seq": seq }));',
        "    }",
        "}",
        "",
        "/// One journalled emission (issue #2345): `start` makes the start record",
        "/// durable before the body runs, `complete` settles it. Dropped without",
        "/// `complete` (the body panicked), it writes `emission-failed`, as the py",
        "/// tier's `_call_within` does. Only the error type is kept: this tier has",
        "/// no redaction funnel for a panic message.",
        "pub struct RevlEmission { seq: Option<u64>, done: bool }",
        "",
        "impl RevlEmission {",
        "    pub fn start(key: &str, method: &str, service: Option<&str>) -> Self {",
        "        RevlEmission { seq: revl_record_emission_start(key, method, service), done: false }",
        "    }",
        "    pub fn complete(mut self) {",
        "        self.done = true;",
        '        revl_record_emission_outcome(self.seq, "emission-complete");',
        "    }",
        "}",
        "",
        "impl Drop for RevlEmission {",
        "    fn drop(&mut self) {",
        "        if self.done {",
        "            return;",
        "        }",
        "        if let (Some(seq), Some(sink)) = (self.seq, revl_wal_sink()) {",
        "            let mut wal = sink.lock().unwrap_or_else(|e| e.into_inner());",
        "            let panicking = std::thread::panicking();",
        '            let rec = serde_json::json!({ "record": "emission-failed", "seq": seq,',
        '                "error": { "type": if panicking { "panic" } else { "early-return" } } });',
        "            if panicking {",
        "                // a second panic while unwinding aborts the process: write",
        "                // best effort and let the body's panic carry on",
        "                use std::io::Write;",
        "                let mut line = serde_json::to_string(&rec).unwrap_or_default();",
        "                line.push('\\n');",
        "                let _ = wal.file.write_all(line.as_bytes());",
        "                let _ = wal.file.sync_all();",
        "            } else {",
        "                wal.write(&rec);",
        "            }",
        "        }",
        "    }",
        "}",
        "",
        "/// The commit-path proof that every recorded transactional seq COMMITTED,",
        "/// so recover SKIPS it — a committed transaction is never rolled back.",
        "/// Called on a clean unload, never on a crash.",
        "pub fn revl_record_discharge() {",
        "    if let Some(sink) = revl_wal_sink() {",
        "        let mut wal = sink.lock().unwrap();",
        "        let seqs = wal.seqs.clone();",
        '        wal.write(&serde_json::json!({ "record": "discharge", "discharged": seqs }));',
        "    }",
        "}",
        "",
        "/// The terminal marker: its PRESENCE is the whole roll-forward decision,",
        "/// its ABSENCE (a crash) is roll-back. Written only after a clean unload.",
        "pub fn revl_record_activation_complete() {",
        "    if let Some(sink) = revl_wal_sink() {",
        "        let mut wal = sink.lock().unwrap();",
        "        wal.write(&serde_json::json!({",
        '            "record": "activation-complete", "generation": 1, "components": []',
        "        }));",
        "    }",
        "}",
        "",
    ]


def _uses_stdlib(ir: dict) -> bool:
    """True when any builtin/len node appears anywhere in the document — or a
    sized `.length` field (item 104): a component-position property-form
    `.length` stays a `field` node marked `sized_length`, and its emit routes
    through the `revl_length` helper trait, so the trait must be emitted for it
    too (else `String::revl_length` is an undefined method, E0599)."""
    found = False

    def walk(node) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            if node.get("kind") in ("builtin", "len") or (
                    node.get("kind") == "field" and node.get("sized_length")):
                found = True
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("components"))
    walk(ir.get("functions"))
    walk(ir.get("tests"))
    return found


def _uses_float_interp(ir: dict) -> bool:
    """True when the canonical Float renderer (revl_ftoa) is needed: any `${…}`
    template interpolates a provably-`Float` expression, or a `Float.to_str()`
    builtin renders one (review item 12) — emitted only then either way."""
    found = False

    def walk(node) -> None:
        nonlocal found
        if found:
            return
        if isinstance(node, dict):
            if node.get("kind") == "interp":
                for part in node.get("parts") or []:
                    if (isinstance(part, (list, tuple)) and len(part) == 2
                            and part[0] == "expr" and _v3_is_float(part[1])):
                        found = True
                        return
            if (node.get("kind") == "builtin" and node.get("method") == "to_str"
                    and node.get("recv") == "Float"):
                found = True
                return
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("components"))
    walk(ir.get("functions"))
    walk(ir.get("tests"))
    return found


def _revl_ftoa_helper() -> list[str]:
    """Canonical Float -> Str: ECMAScript Number::toString (docs/strings.md).
    `{:e}` supplies the shortest round-trip digits; this reformats them into
    the ES notation so `${aFloat}` agrees with every other tier."""
    return [
        "fn revl_ftoa(x: f64) -> String {",
        '    if x.is_nan() { return "NaN".to_string(); }',
        "    if x.is_infinite() {",
        '        return (if x < 0.0 { "-Infinity" } else { "Infinity" }).to_string();',
        "    }",
        '    if x == 0.0 { return "0".to_string(); }',
        '    let sign = if x < 0.0 { "-" } else { "" };',
        '    let s = format!("{:e}", x.abs());',
        "    let (mant, exp): (&str, i64) = match s.find('e') {",
        "        Some(i) => (&s[..i], s[i + 1..].parse().unwrap()),",
        "        None => (s.as_str(), 0),",
        "    };",
        "    let (intpart, frac) = match mant.find('.') {",
        "        Some(i) => (&mant[..i], &mant[i + 1..]),",
        '        None => (mant, ""),',
        "    };",
        '    let mut digits = format!("{}{}", intpart, frac);',
        "    let mut point = intpart.len() as i64 + exp;",
        "    let mut lead = 0;",
        "    let b = digits.clone();",
        "    let bb = b.as_bytes();",
        "    while lead + 1 < bb.len() && bb[lead] == b'0' { lead += 1; point -= 1; }",
        "    digits = digits[lead..].to_string();",
        "    while digits.len() > 1 && digits.ends_with('0') { digits.pop(); }",
        '    if digits == "0" { return "0".to_string(); }',
        "    let k = digits.len() as i64;",
        "    let n = point;",
        "    let body = if k <= n && n <= 21 {",
        '        format!("{}{}", digits, "0".repeat((n - k) as usize))',
        "    } else if 0 < n && n <= 21 {",
        "        let p = n as usize;",
        '        format!("{}.{}", &digits[..p], &digits[p..])',
        "    } else if -6 < n && n <= 0 {",
        '        format!("0.{}{}", "0".repeat((-n) as usize), digits)',
        "    } else {",
        "        let e = n - 1;",
        "        let m = if k > 1 {",
        '            format!("{}.{}", &digits[..1], &digits[1..])',
        "        } else {",
        "            digits.clone()",
        "        };",
        '        let (esign, ea) = if e < 0 { ("-", -e) } else { ("+", e) };',
        '        format!("{}e{}{}", m, esign, ea)',
        "    };",
        '    format!("{}{}", sign, body)',
        "}",
    ]


# --------------------------------------------------------------------------
# interop bridge (docs/interop-bridge.md §3): generated per-service proxy +
# stub, so a cordis-rs process can consume/serve a cross-process key. cordis-rs
# services are static traits, so this is codegen (a runtime-generic proxy is
# impossible in Rust, unlike py attribute access or node's `Proxy`).
# --------------------------------------------------------------------------

# Scalar returns get lenient, hand-written JSON conversions (byte-identical to
# the first cut, so the golden holds). Anything else that is not the opaque
# cordis `Value` is marshalled generically through serde (records, ADTs, Map,
# Result, and their Vec/Option nestings, once the emitted types derive
# Serialize/Deserialize). `Value` alone stays unmarshallable: it is opaque, and
# so is a declared record/variant that CONTAINS one, because `_emit_v3_types`
# gives it only `Clone, Debug` (#3019).
_SCALAR_OPTION = ("Option<String>", "Option<i64>", "Option<bool>", "Option<f64>")

# The EMITTED idents of the declarations that carry the erased value, set by
# `_emit_bridge` for the marshalling predicates below. Empty for a document
# without one, so every existing bridge emits byte-identically.
_BRIDGE_OPAQUE_TYPES: frozenset = frozenset()

# A rendered Rust type's BARE identifiers. A user declaration always renders
# bare (`Blob`, `HashMap`), while a path segment (`std::collections::HashMap`)
# is preceded by `::` and belongs to the prelude, so only the former can name a
# declaration. Matching without that rule made a value-carrying user type named
# `HashMap` mark every unrelated `Map[..]` service parameter as opaque.
_BARE_TYPE_WORD = re.compile(r"(?<!::)\b[A-Za-z_][A-Za-z0-9_]*\b")


def _bridge_serde_ok(rtype: str) -> bool:
    """True when `rtype` can cross via serde: not the opaque cordis `Value`, nor
    a declared type that carries one and so does not derive the serde traits."""
    if re.search(r"\bValue\b", rtype):
        return False
    return not any(word in _BRIDGE_OPAQUE_TYPES
                   for word in _BARE_TYPE_WORD.findall(rtype))


def _result_is_opaque(ok_type: str, err_type: str) -> bool:
    """True when either half of a `Result` cannot cross via serde.

    `_result_to_json`/`_result_ok_err` serde-serialize BOTH halves, so one
    opaque half (a record carrying the erased `Value`) makes the whole Result
    unmarshallable; the method is then treated as the opaque `Value` itself.
    """
    return not (_bridge_serde_ok(ok_type) and _bridge_serde_ok(err_type))


def _split_result(rtype: str):
    """`Result<T, E>` -> (T, E), else None. std `Result` serializes
    externally-tagged, so the bridge encodes it to the canonical
    `{"$kind","$value"}` by hand rather than via serde."""
    match = re.match(r"^Result<(.+)>$", rtype.strip())
    if not match:
        return None
    inner, depth = match.group(1), 0
    for i, ch in enumerate(inner):
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        elif ch == "," and depth == 0:
            return inner[:i].strip(), inner[i + 1:].strip()
    return None


def _result_ok_err(value: str, ok_ty: str, err_ty: str) -> str:
    """Rust expr building a std Result from a canonical `{"$kind","$value"}`."""
    payload = '_r.get("$value").cloned().unwrap_or(serde_json::Value::Null)'
    return (f'{{ let _r = {value}.clone(); '
            f'if _r.get("$kind").and_then(|k| k.as_str()) == Some("Ok") {{ '
            f'Ok(serde_json::from_value::<{ok_ty}>({payload}).expect("bridge: decode Ok")) }} '
            f'else {{ Err(serde_json::from_value::<{err_ty}>({payload}).expect("bridge: decode Err")) }} }}')


def _result_to_json(call: str) -> str:
    """Rust expr encoding a std Result to the canonical `{"$kind","$value"}`."""
    return (f'{{ match {call} {{ '
            f'Ok(_v) => serde_json::json!({{"$kind": "Ok", "$value": serde_json::to_value(&_v).unwrap_or(serde_json::Value::Null)}}), '
            f'Err(_e) => serde_json::json!({{"$kind": "Err", "$value": serde_json::to_value(&_e).unwrap_or(serde_json::Value::Null)}}) }} }}')


def _result_to_json_funneled(call: str) -> str:
    """`_result_to_json`, with the Err payload run through the seam funnel.

    item 421 F5: the Err half is the one place a provider's failure text crosses
    this seam, so it is the one place the funnel has to run. The Ok half is a
    value the caller asked for and is left exactly as it was -- a `Secret[T]`
    return crosses intact and the CONSUMER registers it, as on the other tiers.
    """
    return (f'{{ match {call} {{ '
            f'Ok(_v) => serde_json::json!({{"$kind": "Ok", "$value": serde_json::to_value(&_v).unwrap_or(serde_json::Value::Null)}}), '
            f'Err(_e) => {{ let mut _j = serde_json::to_value(&_e).unwrap_or(serde_json::Value::Null); '
            f'revl_funnel_err_value(&mut _j, args); '
            f'serde_json::json!({{"$kind": "Err", "$value": _j}}) }} }} }}')


def _bridge_arg_ser(name: str, rtype: str) -> str:
    """Serialize a proxy method argument to a serde_json::Value."""
    if rtype in ("String", "i64", "f64", "bool"):
        return f"serde_json::json!({name})"
    result = _split_result(rtype)
    if result is not None and not _result_is_opaque(*result):
        return _result_to_json(name)
    if _bridge_serde_ok(rtype):
        return f"serde_json::to_value(&{name}).unwrap_or(serde_json::Value::Null)"
    return "serde_json::Value::Null"  # opaque Value param: not marshalled


def _bridge_arg_extract(index: int, rtype: str) -> str | None:
    """Extract a stub-dispatch argument from `args[index]` at type `rtype`."""
    if rtype == "String":
        return f'args[{index}].as_str().unwrap_or("").to_string()'
    if rtype == "i64":
        return f"args[{index}].as_i64().unwrap_or(0)"
    if rtype == "f64":
        return f"args[{index}].as_f64().unwrap_or(0.0)"
    if rtype == "bool":
        return f"args[{index}].as_bool().unwrap_or(false)"
    result = _split_result(rtype)
    if result is not None and not _result_is_opaque(*result):
        return _result_ok_err(f"args[{index}]", result[0], result[1])
    if _bridge_serde_ok(rtype):
        return f'serde_json::from_value::<{rtype}>(args[{index}].clone()).expect("bridge: decode arg")'
    return None  # opaque Value param: this method is not served


def _bridge_ret_deser(value: str, rtype: str) -> str | None:
    """Turn a reply serde_json::Value into the method's Rust return type."""
    table = {
        "i64": f"{value}.as_i64().unwrap_or(0)",
        "String": f'{value}.as_str().unwrap_or("").to_string()',
        "bool": f"{value}.as_bool().unwrap_or(false)",
        "f64": f"{value}.as_f64().unwrap_or(0.0)",
        "()": f"{{ let _ = {value}; }}",
        "Option<String>": f"{value}.as_str().map(|s| s.to_string())",
        "Option<i64>": f"{value}.as_i64()",
        "Option<bool>": f"{value}.as_bool()",
        "Vec<Value>": (f"{value}.as_array().map(|a| a.iter().map(|x| "
                       f"Value::new(x.to_string())).collect()).unwrap_or_default()"),
    }
    if rtype in table:
        return table[rtype]
    result = _split_result(rtype)
    if result is not None and not _result_is_opaque(*result):
        return _result_ok_err(value, result[0], result[1])
    if _bridge_serde_ok(rtype):
        return f'serde_json::from_value::<{rtype}>({value}.clone()).expect("bridge: decode return")'
    return None  # opaque cordis Value: not marshallable


def _bridge_ret_ser(call: str, rtype: str) -> str:
    """Serialize a stub method's return value to a serde_json::Value."""
    if rtype in ("i64", "String", "bool", "f64") or rtype in _SCALAR_OPTION:
        return f"serde_json::json!({call})"
    if rtype == "()":
        return f"{{ {call}; serde_json::Value::Null }}"
    if rtype == "Vec<Value>":
        return (f"{{ let _r = {call}; serde_json::json!(_r.iter().map(|v| "
                f"v.downcast::<String>().map(|s| (*s).clone()).unwrap_or_default())"
                f".collect::<Vec<_>>()) }}")
    result = _split_result(rtype)
    if result is not None and not _result_is_opaque(*result):
        # item 421 F5: only a document that declares a `Secret[T]` carries the
        # funnel, so a marking-free unit stays byte-identical (`_SECRET_MODE`).
        return _result_to_json_funneled(call) if _SECRET_MODE else _result_to_json(call)
    if _bridge_serde_ok(rtype):
        return f"{{ let _r = {call}; serde_json::to_value(&_r).unwrap_or(serde_json::Value::Null) }}"
    return f"{{ let _ = {call}; serde_json::Value::Null }}"  # opaque Value return


def _emit_bridge(ir: dict) -> list[str]:
    services = ir.get("services") or {}
    components = ir.get("components") or []
    types = ir.get("types") or {}
    if not services:
        return []
    global _BRIDGE_OPAQUE_TYPES
    _BRIDGE_OPAQUE_TYPES = frozenset(
        _ident(name, "type name") for name in _value_carrying_types(types))
    provided: dict[str, str] = {}
    for component in components:
        for key, service in (component.get("provides") or {}).items():
            provided[key] = service

    out: list[str] = [
        "// ---- interop bridge (generated; docs/interop-bridge.md) ----",
        "use std::io::{BufRead, Write};",
        "use std::os::unix::net::UnixStream;",
        "",
        "fn _revl_rpc(socket: &str, key: &str, method: &str, args: Vec<serde_json::Value>) -> serde_json::Value {",
        "    let request = serde_json::json!({ \"key\": key, \"method\": method, \"args\": args });",
        "    let mut stream = None;",
        "    for _ in 0..200 {",
        "        match UnixStream::connect(socket) {",
        "            Ok(s) => { stream = Some(s); break; }",
        "            Err(_) => std::thread::sleep(std::time::Duration::from_millis(50)),",
        "        }",
        "    }",
        "    let stream = stream.expect(\"bridge connect (provider never came up)\");",
        "    let mut writer = stream.try_clone().expect(\"clone stream\");",
        "    let mut line = serde_json::to_string(&request).unwrap();",
        "    line.push('\\n');",
        "    writer.write_all(line.as_bytes()).expect(\"write request\");",
        "    let mut reader = std::io::BufReader::new(stream);",
        "    let mut response = String::new();",
        "    reader.read_line(&mut response).expect(\"read reply\");",
        "    let reply: serde_json::Value = serde_json::from_str(&response).expect(\"parse reply\");",
        "    if !reply[\"ok\"].as_bool().unwrap_or(false) {",
        "        panic!(\"bridge remote error: {}\", reply[\"error\"]);",
        "    }",
        "    reply[\"value\"].clone()",
        "}",
        "",
    ]

    for sname, service in services.items():
        methods = service.get("methods") or {}
        # consumer-side proxy
        out.append(f"pub struct {sname}Proxy {{ pub socket: String, pub key: String }}")
        out.append(f"impl {_svc(sname)} for {sname}Proxy {{")
        for mname, method in methods.items():
            params = method.get("params") or []
            proxy_params = [
                (_ident(p.get("name"), "parameter"),
                 _rust_type(p.get("type"), types))
                for p in params
            ]
            plist = ", ".join(f"{name}: {ptype}" for name, ptype in proxy_params)
            ret = _rust_type(method.get("returns"), types) if method.get("returns") else "()"
            argvec = ", ".join(
                _bridge_arg_ser(name, ptype) for name, ptype in proxy_params
            )
            deser = _bridge_ret_deser("_v", ret)
            out.append(f"    fn {_method_ident(mname)}(&self, {plist}) -> {ret} {{")
            if deser is None:
                out.append(f'        panic!("bridge proxy: unsupported return type for {sname}.{mname}");')
            else:
                out.append(f'        let _v = _revl_rpc(&self.socket, &self.key, "{mname}", vec![{argvec}]);')
                out.append(f"        {deser}")
            out.append("    }")
        out.append("}")
        # provider-side dispatch. Issue #1634: a call this cannot make is an
        # `Err`, never `null` (which the runner used to send as `ok: true`).
        out.append(f"fn _revl_dispatch_{_snake(sname)}(svc: &dyn {_svc(sname)}, method: &str, "
                   "args: &[serde_json::Value]) -> Result<serde_json::Value, String> {")
        out.append("    match method {")
        for mname, method in methods.items():
            params = method.get("params") or []
            ret = _rust_type(method.get("returns"), types) if method.get("returns") else "()"
            extracts = [_bridge_arg_extract(i, _rust_type(p.get("type"), types)) for i, p in enumerate(params)]
            if any(e is None for e in extracts):
                out.append(f'        "{mname}" => Err("{sname}.{mname} cannot be called across a '
                           'seam: a parameter type has no wire form".to_string()),')
                continue
            call = f"svc.{_method_ident(mname)}({', '.join(extracts)})"
            out.append(f'        "{mname}" => Ok({_bridge_ret_ser(call, ret)}),')
        out.append(f'        _ => Err(format!("method \'{{method}}\' is not exported for service {sname}")),')
        out.append("    }")
        out.append("}")
        out.append("")

    # key -> service name (over provided keys)
    out.append("pub fn _revl_service_of(key: &str) -> Option<&'static str> {")
    out.append("    match key {")
    for key, service in provided.items():
        out.append(f'        "{key}" => Some("{service}"),')
    out.append("        _ => None,")
    out.append("    }")
    out.append("}")
    out.append("")

    # consumer: a plugin that provides `key` via the right proxy
    out.append("pub fn _revl_proxy_plugin(key: &str, service: &str, socket: String) "
               "-> Option<cordis::PluginHandle> {")
    out.append("    let key_string = key.to_string();")
    out.append("    match service {")
    for sname in services:
        out.append(f'        "{sname}" => Some(cordis::plugin_sync::<(), _>(')
        out.append(f'            "{sname}Proxy",')
        out.append("            cordis::Inject::none(),")
        out.append("            move |ctx, _config| {")
        out.append(f"                let proxy: Box<dyn {_svc(sname)}> = Box::new({sname}Proxy "
                   "{ socket: socket.clone(), key: key_string.clone() });")
        out.append("                ctx.provide(key_string.as_str(), proxy)?;")
        out.append("                Ok(cordis::PluginOutput::none())")
        out.append("            },")
        out.append("        )),")
    out.append("        _ => None,")
    out.append("    }")
    out.append("}")
    out.append("")

    # provider/probe: require a locally-provided key and dispatch to it. A key
    # whose provider cannot be resolved, or that no component provides, is an
    # `Err` (issue #1634).
    out.append("pub fn _revl_invoke(ctx: &cordis::Context, key: &str, method: &str, "
               "args: &[serde_json::Value]) -> Result<serde_json::Value, String> {")
    out.append("    match key {")
    for key, service in provided.items():
        out.append(f'        "{key}" => match ctx.require::<Box<dyn {_svc(service)}>>("{key}") {{')
        out.append(f"            Ok(svc) => _revl_dispatch_{_snake(service)}(&**svc, method, args),")
        out.append(f'            Err(_) => Err("no provider for key \'{key}\' right now".to_string()),')
        out.append("        },")
    out.append('        _ => Err(format!("key \'{key}\' is not provided by this process")),')
    out.append("    }")
    out.append("}")
    out.append("")

    # component name -> plugin handle
    out.append("pub fn plugin_by_name(name: &str) -> Option<cordis::PluginHandle> {")
    out.append("    match name {")
    for component in components:
        snake = _snake(component["name"])
        out.append(f'        "{snake}" => Some({_snake_fn(component["name"])}()),')
    out.append("        _ => None,")
    out.append("    }")
    out.append("}")
    out.append("")

    # component name -> context isolated for that component's realm placements.
    # cordis fixes a fiber's isolation scope at plug time (its `Inject` gate is
    # evaluated against this context, before the plugin body runs), so every
    # plug site must isolate the context HERE rather than inside the plugin
    # body. This mirrors the python/typescript `plug()` helper and is what
    # lets an isolated `requires kv in realm("t")` reactively link to an
    # isolated provider in the same realm instead of hanging Pending.
    out.append("pub fn _revl_isolate_ctx(ctx: &cordis::Context, name: &str) -> cordis::Context {")
    out.append("    match name {")
    for component in components:
        isolate = component.get("isolate") or {}
        if not isolate:
            continue
        snake = _snake(component["name"])
        expr = "ctx"
        for key, realm in isolate.items():
            expr += (f".isolate_with({_string(key)}, "
                     f"_revl_realm({_string(realm)}, {_string(key)}))")
        out.append(f'        "{snake}" => {expr},')
    out.append("        _ => ctx.clone(),")
    out.append("    }")
    out.append("}")
    out.append("")

    # component name -> loaded Fiber, building the typed config from the
    # placement spec's `config` object (keyed by component name).
    out.append("pub fn _revl_load(ctx: &cordis::Context, name: &str, config: &serde_json::Value) "
               "-> Option<cordis::Fiber> {")
    out.append("    match name {")
    for component in components:
        snake = _snake(component["name"])
        pascal = component["name"]
        fields = component.get("config") or []
        out.append(f'        "{snake}" => {{')
        # Isolate the registration context so the fiber carries the realm
        # scope its reactive gate and provisions resolve against.
        out.append(f'            let ctx = _revl_isolate_ctx(ctx, "{snake}");')
        if fields:
            out.append(f'            let _c = config.get("{pascal}").cloned().unwrap_or(serde_json::Value::Null);')
            out.append(f"            Some(ctx.plugin({_snake_fn(pascal)}(), {pascal}Config {{")
            for field in fields:
                fname = _ident(field.get("name"), "config field")
                ftype = _rust_type(field.get("type"))
                default = _config_default_lit(field.get("default"), ftype)
                if ftype == "String":
                    out.append(f'                {fname}: _c.get("{fname}").and_then(|v| v.as_str())'
                               f".map(|s| s.to_string()).unwrap_or_else(|| " + default + "),")
                elif ftype == "i64":
                    out.append(f'                {fname}: _c.get("{fname}").and_then(|v| v.as_i64())'
                               f".unwrap_or({default}),")
                elif ftype == "f64":
                    out.append(f'                {fname}: _c.get("{fname}").and_then(|v| v.as_f64())'
                               f".unwrap_or({default}),")
                elif ftype == "bool":
                    out.append(f'                {fname}: _c.get("{fname}").and_then(|v| v.as_bool())'
                               f".unwrap_or({default}),")
                else:
                    out.append(f"                {fname}: {default},")
            out.append("            }))")
        else:
            out.append(f"            Some(ctx.plugin({_snake_fn(pascal)}(), ()))")
        out.append("        },")
    out.append("        _ => None,")
    out.append("    }")
    out.append("}")
    out.append("")
    return out


def _has_emission_externs(externs: list) -> bool:
    """Issue #2345: does the document declare an `extern emission fn`, which
    record mode journals before its body runs?"""
    return any(ext.get("class") == "emission" for ext in externs)


def _uses_teardown(components: list, externs: list) -> bool:
    """item 243 Slice 2b: does any component need `RevlTeardown` (a
    `witnessed` extern call, or `emit ... compensate`, activation- or
    method-body)? Gates `_revl_teardown_preamble` so a program using
    neither emits byte-identically to before this slice."""
    witnessed = {ext["name"]: ext for ext in externs if ext.get("class") == "witnessed"}
    compensated = _compensated_table(externs)
    return any(_component_needs_teardown(c, witnessed, compensated) for c in components)


def _emit_components(ir: dict, components: list) -> list[str]:
    global _RECORD_SINK
    out: list[str] = []
    out.extend(_emit_service_traits(ir.get("services") or {}, ir.get("types") or {}))
    out.extend(_emit_host_stubs(ir))
    # item 421 F6: the declared-Secret[T] runtime registry, imported once, only
    # for a document that declares one (`_SECRET_MODE`). The registry lives in
    # the runner crate so its console channels (item 421 F6(c)) can read it; a
    # secret-free document carries no import, so every existing golden and the
    # selfhost mirror stay byte-identical.
    if _SECRET_MODE:
        out.extend(_emit_secret_registry())
    if _uses_timer(components) or _tests_use_advance(ir.get("tests") or []):
        out.extend(_revl_timer_preamble())
    if _uses_stdlib(ir):
        out.extend(_stdlib_helper_traits())
    if _uses_float_interp(ir):
        out.extend(_revl_ftoa_helper())
    if _needs_realm_helper(components):
        out.extend(_revl_realm_helper(components))
    if _uses_spawn(components):
        out.extend(_revl_spawn_handle())
    if _uses_teardown(components, ir.get("externs") or []):
        out.extend(_revl_teardown_preamble())
        if _UI_SCOPES:
            out.extend(_REVL_UI_TRANSACTION.splitlines() + [""])
    _RECORD_SINK = _RECORD_MODE and bool(components) and (
        _uses_teardown(components, ir.get("externs") or [])
        or _has_emission_externs(ir.get("externs") or [])
        or _has_service_emits(components))
    if _RECORD_SINK:
        # item 322 Slice 2: the durable WAL sink rides alongside the teardown
        # accumulator (a witnessed transactional step needs both). Issue #2345:
        # also for a journalled `extern emission fn`. Gated so a non-record
        # emission (every existing golden) is byte-identical.
        out.extend(_revl_record_preamble())
    for component in components:
        out.extend(_emit_component_auto(component, ir.get("services") or {}, ir))
    out.extend(_emit_bridge(ir))
    return out


def _emit_v1(ir: dict) -> str:
    components = ir.get("components") or []
    if not components:
        raise EmitError("IR document has no components")
    out = _module_header(1)
    out.extend(_emit_components(ir, components))
    return "\n".join(out).rstrip() + "\n"


def _emit_v2(ir: dict) -> str:
    components = ir.get("components") or []
    if not components:
        raise EmitError("IR document has no components")
    out = _module_header(2)
    out.extend(_emit_components(ir, components))
    return "\n".join(out).rstrip() + "\n"


def _emit_v3(ir: dict) -> str:
    components = ir.get("components") or []
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    if not components and not types and not functions and not externs and not tests:
        raise EmitError("IR document has no components, types, functions, externs, or tests")
    out = _module_header(3)
    # issue #540: the whole-program scans a `_V3Ctx` needs depend only on
    # `functions`/`types`, so compute them ONCE and share the bundle across the
    # function, test, and lifecycle-test ctx builds below (they used to each
    # rebuild `_V3Ctx` and rerun the scans). Byte-identical output.
    analyses = _V3Analyses(functions, types)
    if types:
        out.extend(_emit_v3_types(types))
    if externs:
        out.extend(_emit_v3_externs(externs, types,
                                    journal=_RECORD_MODE and bool(components)))
    if functions:
        out.extend(_emit_v3_functions(functions, types, externs, analyses))
    if tests:
        pure = [t for t in tests if not t.get("lifecycle")]
        lifecycle = [t for t in tests if t.get("lifecycle")]
        if pure:
            out.extend(_emit_v3_tests(pure, types, functions, externs, analyses))
        if lifecycle:
            out.extend(_emit_v3_lifecycle_tests(
                lifecycle, types, functions, externs,
                ir.get("services") or {}, components, analyses))
    # issue #3611: the functions `decode`/`encode` call; nothing when unused
    out.extend(_rs_codec_section(ir, types))
    out.extend(_emit_components(ir, components))
    return "\n".join(out).rstrip() + "\n"


# ------------------------------------------------------------ typed holes

def _refuse_holes(ir: dict) -> None:
    """A typed hole is an unmet obligation, not code (docs/holes.md).

    Emitting one would put a placeholder into Rust and make rustc the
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
        f"refusing to emit Rust: this document still has {len(found)} typed "
        f"hole(s) — {where}. A hole type-checks so the surrounding draft can "
        f"be checked, but it has no implementation and there is nothing to "
        f"lower. Fill every hole, then emit (docs/holes.md)."
    )

# A `fault test` is executed by driving a real activation and inspecting the
# runtime's residue afterwards (docs/fault-tests.md).  The cordis-rs tier
# has no such driver, so it is refused loudly instead of being dropped on the
# floor: a silently-missing fault test is a guarantee nobody is checking.
def _refuse_fault_tests(ir) -> None:
    fault_tests = (ir or {}).get("fault_tests") or []
    if not fault_tests:
        return
    names = ", ".join(repr(unit.get("name")) for unit in fault_tests)
    raise EmitError(
        f"fault tests do not lower to the cordis-rs tier ({names}) — `fault test` runs "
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
        refuse_deferred_on_ownerless_tier(ir, "rust")
        refuse_approval_on_ownerless_tier(ir, "rust")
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
        refuse_validated_on_unvalidating_tier(ir, "rust")
    except RevlError as exc:
        raise EmitError(exc.message) from None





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



def _refuse_codec(ir: dict) -> None:
    """Issue #3611: `decode`/`encode` run in this tier's typed core (fns and
    tests, `_emit_v3`). A component body has no codec functions here, so a
    form there refuses by name rather than emit a call to nothing (the gate
    reports it as TIER_REFUSED)."""
    from revl.codec_plan import codec_nodes
    found = codec_nodes(ir.get("components") if isinstance(ir, dict) else None)
    if found:
        raise EmitError(
            f"`{found[0]['kind']}` is not available on rust yet in a component "
            f"body: it runs in this tier's fns and tests, and in a component "
            f"on the py and ts tiers (docs/stdlib-json.md)")


# --------------------------------------------------------------------------
# issue #3611: `decode T from v` and `encode v` on the rust tier
# --------------------------------------------------------------------------
#
# A record is a struct and a variant an enum, so the codec is not a run-time
# walk over a type table as on py and ts: the emitter writes one
# `revl_dec_<T>` and one `revl_enc_<T>` per type the document's forms reach
# (`revl.codec_plan`). They read and write the `serde_json::Value` that
# `json_parse` boxes into `cordis::Value` on this tier, and give the same
# first error, word for word, as the py tier's `decode_value`. A decoder takes
# `None` for a record member the object does not have.
#
# Int: serde_json keeps an integer up to 2^64 - 1 exact (i64 or u64), so an
# integer in the i64 range decodes and one past 2^63 - 1 is `integer out of
# range`, as on py and ts. serde_json reads `-0` and an integer literal past
# 2^64 - 1 as an f64; `revl_json_is_integer` tells those by value (a negative
# zero, a whole f64 of 2^63 or more), so `-0` decodes to 0 and the literal is
# `integer out of range`. With no spelling kept, `-0.0` and `1e19` are counted
# as integers too, where py and ts say `number`.
#
# `encode` writes a record's members in declared order (serde_json carries
# `preserve_order`) and a `Map`'s entries in sorted key order: a rust HashMap
# has no insertion order to keep. A non-finite Float has no JSON spelling, so
# `encode` of one panics, as `json_stringify` refuses one on every tier.

_RS_CODEC_RUNTIME = """// ---- issue #3611: decode and encode -------------------------------------
struct RevlCodecErr { path: String, expected: String, found: String }

fn revl_codec_err(path: &str, expected: &str, found: &str) -> RevlCodecErr {
    RevlCodecErr { path: path.to_string(), expected: expected.to_string(), found: found.to_string() }
}

/// The kind of JSON value found (never the value); `None` is a member the
/// object does not have.
fn revl_json_kind(v: Option<&serde_json::Value>) -> String {
    match v {
        None => "missing",
        Some(serde_json::Value::Null) => "null",
        Some(serde_json::Value::Bool(_)) => "boolean",
        Some(serde_json::Value::Number(n)) => if revl_json_is_integer(n) { "integer" } else { "number" },
        Some(serde_json::Value::String(_)) => "string",
        Some(serde_json::Value::Array(_)) => "array",
        Some(serde_json::Value::Object(_)) => "object",
    }.to_string()
}

/// Whether a JSON number is an integer as the py tier counts it (an integer
/// literal). serde_json reads an integer literal as an i64 or a u64, except
/// `-0` and a literal past 2^64 - 1, which it reads as an f64. Those two are
/// told by value: a negative zero, or a whole f64 of 2^63 or more. serde_json
/// keeps no spelling, so `-0.0` and `1e19` are counted as integers too.
fn revl_json_is_integer(n: &serde_json::Number) -> bool {
    match n.as_f64() {
        Some(f) if n.is_f64() => (f == 0.0 && f.is_sign_negative())
            || (f.fract() == 0.0 && f.abs() >= 9223372036854775808.0),
        _ => true,
    }
}

fn revl_codec_fail(path: &str, expected: &str, v: Option<&serde_json::Value>) -> RevlCodecErr {
    RevlCodecErr { path: path.to_string(), expected: expected.to_string(), found: revl_json_kind(v) }
}

/// An object's keys in code-point order (byte order of the UTF-8 is the same
/// order), so the first error is the same on every tier.
fn revl_codec_keys(m: &serde_json::Map<String, serde_json::Value>) -> Vec<&String> {
    let mut keys: Vec<&String> = m.keys().collect();
    keys.sort();
    keys
}

const REVL_B64: &[u8; 64] = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

fn revl_b64_encode(bytes: &[u8]) -> String {
    let mut out = String::with_capacity((bytes.len() + 2) / 3 * 4);
    for chunk in bytes.chunks(3) {
        let b = [chunk[0], *chunk.get(1).unwrap_or(&0), *chunk.get(2).unwrap_or(&0)];
        let n = ((b[0] as u32) << 16) | ((b[1] as u32) << 8) | (b[2] as u32);
        for i in 0..4 {
            if i <= chunk.len() {
                out.push(REVL_B64[((n >> (18 - 6 * i)) & 63) as usize] as char);
            } else {
                out.push('=');
            }
        }
    }
    out
}

fn revl_b64_digit(c: u8) -> Option<u32> {
    match c {
        b'A'..=b'Z' => Some((c - b'A') as u32),
        b'a'..=b'z' => Some((c - b'a' + 26) as u32),
        b'0'..=b'9' => Some((c - b'0' + 52) as u32),
        b'+' => Some(62),
        b'/' => Some(63),
        _ => None,
    }
}

/// Padded standard base64, as the py tier's `b64decode(validate=True)` reads
/// it; `None` for any other text.
fn revl_b64_decode(text: &str) -> Option<Vec<u8>> {
    let s = text.as_bytes();
    if s.len() % 4 != 0 {
        return None;
    }
    let pad = s.iter().rev().take_while(|c| **c == b'=').count();
    if pad > 2 {
        return None;
    }
    let body = &s[..s.len() - pad];
    let mut out = Vec::with_capacity(s.len() / 4 * 3);
    let mut n: u32 = 0;
    let mut bits = 0;
    for &c in body {
        n = (n << 6) | revl_b64_digit(c)?;
        bits += 6;
        if bits >= 8 {
            bits -= 8;
            out.push((n >> bits) as u8);
            n &= (1 << bits) - 1;
        }
    }
    Some(out)
}
"""


def _rs_codec_decoder(t: str, types: dict) -> list[str]:
    from revl.codec_plan import mangle, split_type, variant_expected
    rt = _rust_type(t, types)
    head, args = split_type(t)
    q = _string
    J = "serde_json::Value"
    out = ["#[allow(non_snake_case)]", f"fn revl_dec_{mangle(t)}(v: Option<&{J}>, path: &str) "
           f"-> Result<{rt}, RevlCodecErr> {{"]
    if t == "Str":
        out += [f"    if let Some({J}::String(s)) = v {{ return Ok(s.clone()); }}",
                f"    Err(revl_codec_fail(path, {q(t)}, v))"]
    elif t == "Int":
        out += [f"    if let Some({J}::Number(n)) = v {{",
                "        if let Some(i) = n.as_i64() { return Ok(i); }",
                "        if n.is_f64() && revl_json_is_integer(n) && n.as_f64() == Some(0.0) {",
                "            return Ok(0);",
                "        }",
                "        if revl_json_is_integer(n) {",
                f"            return Err(revl_codec_err(path, {q(t)}, \"integer out of range\"));",
                "        }", "    }",
                f"    Err(revl_codec_fail(path, {q(t)}, v))"]
    elif t == "Float":
        out += [f"    if let Some({J}::Number(n)) = v {{",
                "        if let Some(f) = n.as_f64() { return Ok(f); }", "    }",
                f"    Err(revl_codec_fail(path, {q(t)}, v))"]
    elif t == "Unit":
        out += [f"    if let Some({J}::Null) = v {{ return Ok(()); }}",
                f"    Err(revl_codec_fail(path, {q(t)}, v))"]
    elif t == "Bool":
        out += [f"    if let Some({J}::Bool(b)) = v {{ return Ok(*b); }}",
                f"    Err(revl_codec_fail(path, {q(t)}, v))"]
    elif t == "Bytes":
        out += [f"    if let Some({J}::String(s)) = v {{",
                "        return revl_b64_decode(s).ok_or_else(|| "
                f"revl_codec_err(path, {q('Bytes (base64)')}, \"string\"));",
                "    }",
                f"    Err(revl_codec_fail(path, {q('Bytes (base64)')}, v))"]
    elif head == "Opt" and len(args) == 1:
        expected = f"{t} (null for None)"
        out += ["    match v {",
                f"        None => Err(revl_codec_err(path, {q(expected)}, \"missing\")),",
                f"        Some({J}::Null) => Ok(None),",
                f"        Some(_) => match revl_dec_{mangle(args[0])}(v, path) {{",
                "            Ok(x) => Ok(Some(x)),",
                f"            Err(e) if e.path == path => Err(revl_codec_err(path, {q(expected)}, &e.found)),",
                "            Err(e) => Err(e),", "        },", "    }"]
    elif head == "List" and len(args) == 1:
        out += [f"    let Some({J}::Array(xs)) = v else {{ return Err(revl_codec_fail(path, {q(t)}, v)); }};",
                "    let mut out = Vec::with_capacity(xs.len());",
                "    for (i, item) in xs.iter().enumerate() {",
                f"        out.push(revl_dec_{mangle(args[0])}(Some(item), &format!(\"{{}}[{{}}]\", path, i))?);",
                "    }", "    Ok(out)"]
    elif head == "Map" and len(args) == 2:
        out += [f"    let Some({J}::Object(m)) = v else {{ return Err(revl_codec_fail(path, {q(t)}, v)); }};",
                "    let mut out = std::collections::HashMap::new();",
                "    for k in revl_codec_keys(m) {",
                f"        let x = revl_dec_{mangle(args[1])}(m.get(k), &format!(\"{{}}.{{}}\", path, k))?;",
                "        out.insert(k.clone(), x);", "    }", "    Ok(out)"]
    elif (types.get(t) or {}).get("kind") == "record":
        fields = types[t].get("fields") or {}
        closed = f"no such member ({t} is closed)"
        out += [f"    let Some({J}::Object(m)) = v else {{ return Err(revl_codec_fail(path, {q(t)}, v)); }};",
                "    for k in revl_codec_keys(m) {",
                "        match k.as_str() {"]
        if fields:
            out.append("            " + " | ".join(q(f) for f in fields) + " => {}")
        out += [f"            _ => return Err(revl_codec_err(&format!(\"{{}}.{{}}\", path, k), {q(closed)}, &revl_json_kind(m.get(k)))),",
                "        }", "    }"]
        inits = []
        for i, (field, ftype) in enumerate(fields.items()):
            fpath = f"&format!(\"{{}}.{{}}\", path, {q(field)})"
            if split_type(ftype)[0] == "Opt":
                out.append(f"    let f{i} = revl_dec_{mangle(ftype)}(m.get({q(field)}), {fpath})?;")
            else:
                out += [f"    let f{i} = match m.get({q(field)}) {{",
                        f"        None => return Err(revl_codec_err({fpath}, {q(ftype)}, \"missing\")),",
                        f"        Some(item) => revl_dec_{mangle(ftype)}(Some(item), {fpath})?,",
                        "    };"]
            inits.append(f"{_ident(field, 'record field')}: f{i}")
        out.append(f"    Ok({_ident(t, 'type name')} {{ {', '.join(inits)} }})")
    elif (types.get(t) or {}).get("kind") == "variant":
        spec = types[t]
        ename = _ident(t, "type name")
        expected = variant_expected(t, spec)
        out += [f"    let Some({J}::Object(m)) = v else {{ return Err(revl_codec_fail(path, {q(expected)}, v)); }};",
                "    let tagv = match m.get(\"tag\") {",
                f"        None => return Err(revl_codec_err(&format!(\"{{}}.tag\", path), {q(expected)}, \"missing\")),",
                "        Some(tagv) => tagv,", "    };",
                f"    let {J}::String(tag) = tagv else {{",
                f"        return Err(revl_codec_err(&format!(\"{{}}.tag\", path), {q(expected)}, &revl_json_kind(Some(tagv))));",
                "    };",
                "    match tag.as_str() {"]
        for case in spec.get("cases") or []:
            cname = case.get("name")
            payload = case.get("payload")
            closed = f"no such member ({t}.{cname} is closed)"
            allowed = '"tag" | "value"' if payload else '"tag"'
            cident = _ident(cname, "case name")
            out += [f"        {q(cname)} => {{",
                    "            for k in revl_codec_keys(m) {",
                    f"                if !matches!(k.as_str(), {allowed}) {{",
                    f"                    return Err(revl_codec_err(&format!(\"{{}}.{{}}\", path, k), {q(closed)}, &revl_json_kind(m.get(k))));",
                    "                }", "            }"]
            if payload:
                out += ["            let pv = match m.get(\"value\") {",
                        f"                None => return Err(revl_codec_err(&format!(\"{{}}.value\", path), {q(payload)}, \"missing\")),",
                        "                Some(pv) => pv,", "            };",
                        f"            Ok({ename}::{cident}(revl_dec_{mangle(payload)}(Some(pv), &format!(\"{{}}.value\", path))?))"]
            else:
                out.append(f"            Ok({ename}::{cident})")
            out.append("        }")
        out += [f"        _ => Err(revl_codec_err(&format!(\"{{}}.tag\", path), {q(expected)}, \"unknown case\")),",
                "    }"]
    else:
        raise EmitError(
            f"`decode` of a type that reaches `{t}` is not available on "
            f"rust: `{t}` has no JSON codec on this tier")
    out += ["}", ""]
    return out


def _rs_codec_encoder(t: str, types: dict) -> list[str]:
    from revl.codec_plan import mangle, split_type
    rt = _rust_type(t, types)
    head, args = split_type(t)
    q = _string
    J = "serde_json::Value"
    out = ["#[allow(non_snake_case)]", f"fn revl_enc_{mangle(t)}(x: &{rt}) -> {J} {{"]
    if t == "Str":
        out.append(f"    {J}::String(x.clone())")
    elif t in ("Int", "Bool"):
        out.append(f"    {J}::from(*x)")
    elif t == "Unit":
        out.append(f"    {J}::Null")
    elif t == "Float":
        out.append(f"    {J}::Number(serde_json::Number::from_f64(*x).expect("
                   f"\"encode: a non-finite Float has no JSON spelling\"))")
    elif t == "Bytes":
        out.append(f"    {J}::String(revl_b64_encode(x))")
    elif head == "Opt" and len(args) == 1:
        out.append(f"    match x {{ None => {J}::Null, Some(v) => revl_enc_{mangle(args[0])}(v) }}")
    elif head == "List" and len(args) == 1:
        out.append(f"    {J}::Array(x.iter().map(|v| revl_enc_{mangle(args[0])}(v)).collect())")
    elif head == "Map" and len(args) == 2:
        out += ["    let mut keys: Vec<&String> = x.keys().collect();",
                "    keys.sort();",
                "    let mut m = serde_json::Map::new();",
                f"    for k in keys {{ m.insert(k.clone(), revl_enc_{mangle(args[1])}(&x[k])); }}",
                f"    {J}::Object(m)"]
    elif (types.get(t) or {}).get("kind") == "record":
        out.append("    let mut m = serde_json::Map::new();")
        for field, ftype in (types[t].get("fields") or {}).items():
            out.append(f"    m.insert({q(field)}.to_string(), "
                       f"revl_enc_{mangle(ftype)}(&x.{_ident(field, 'record field')}));")
        out.append(f"    {J}::Object(m)")
    elif (types.get(t) or {}).get("kind") == "variant":
        ename = _ident(t, "type name")
        out += ["    let mut m = serde_json::Map::new();", "    match x {"]
        for case in types[t].get("cases") or []:
            cname = case.get("name")
            payload = case.get("payload")
            cident = _ident(cname, "case name")
            if payload:
                out += [f"        {ename}::{cident}(v) => {{",
                        f"            m.insert(\"tag\".to_string(), {J}::String({q(cname)}.to_string()));",
                        f"            m.insert(\"value\".to_string(), revl_enc_{mangle(payload)}(v));",
                        "        }"]
            else:
                out.append(f"        {ename}::{cident} => {{ m.insert(\"tag\".to_string(), "
                           f"{J}::String({q(cname)}.to_string())); }}")
        out += ["        #[allow(unreachable_patterns)]",
                f"        _ => panic!({q('encode: a value that is no case of ' + t)}),",
                "    }", f"    {J}::Object(m)"]
    else:
        raise EmitError(
            f"`encode` of a type that reaches `{t}` is not available on "
            f"rust: `{t}` has no JSON codec on this tier")
    out += ["}", ""]
    return out


def _rs_codec_section(ir: dict, types: dict) -> list[str]:
    """The codec runtime and the per-type functions a document's `decode` and
    `encode` forms call, or nothing when it has none."""
    from revl.codec_plan import codec_nodes, decode_error_type, mangle, reach
    nodes = codec_nodes(ir.get("functions")) + codec_nodes(ir.get("tests"))
    if not nodes:
        return []
    decode_roots = [n["type"] for n in nodes if n["kind"] == "decode"]
    encode_roots = [n["type"] for n in nodes if n["kind"] == "encode"]
    out = [_RS_CODEC_RUNTIME]
    if decode_roots:
        err_type = decode_error_type(types)
        if err_type is None:
            raise EmitError("`decode` needs `DecodeError` from stdlib/json.rvl")
        rerr = _ident(err_type, "type name")
        for t in reach(decode_roots, types):
            out.extend(_rs_codec_decoder(t, types))
        for t in dict.fromkeys(decode_roots):
            rt = _rust_type(t, types)
            out += ["#[allow(non_snake_case)]", f"fn revl_decode_{mangle(t)}(v: &Value) -> Result<{rt}, {rerr}> {{",
                    "    let fail = |e: RevlCodecErr| "
                    f"{rerr} {{ path: e.path, expected: e.expected, found: e.found }};",
                    "    match v.downcast::<serde_json::Value>() {",
                    f"        Ok(j) => revl_dec_{mangle(t)}(Some(&*j), \"$\").map_err(fail),",
                    f"        Err(_) => Err(fail(revl_codec_err(\"$\", {_string(t)}, "
                    "\"non-JSON value\"))),",
                    "    }", "}", ""]
    for t in reach(encode_roots, types):
        out.extend(_rs_codec_encoder(t, types))
    for t in dict.fromkeys(encode_roots):
        rt = _rust_type(t, types)
        out += ["#[allow(non_snake_case)]", f"fn revl_encode_{mangle(t)}(x: &{rt}) -> Value {{",
                f"    Value::new(revl_enc_{mangle(t)}(x))", "}", ""]
    return out


def emit(ir: dict, record: bool = False) -> str:
    """Emit one Rust module (crate root) for an IR document.

    `record=True` (item 322 Slice 2) wires the witnessed teardown to a durable
    WAL sink (the rust host recording channel) so a crash BEFORE commit is
    recoverable by `revl recover`. It is OFF by default and gated everywhere it
    touches emission, so a non-recording program — every existing golden — emits
    byte-identically; only a program emitted in record mode carries the
    recording preamble and the per-descriptor `revl_record_transactional` calls.
    Mirrors backends/go/emit.py's `emit(..., record=...)`.
    """
    global _RECORD_MODE, _SECRET_MODE, _JOURNAL_MODE, _RECORD_SINK
    _RECORD_MODE = record
    _RECORD_SINK = False
    if not isinstance(ir, dict):
        raise EmitError("IR document must be a dict")
    ir = _dedup_colour_erased_poly_externs(ir)  # item 388, stage 6
    _refuse_holes(ir)
    _refuse_deferred_emissions(ir)
    _refuse_validated_emissions(ir)
    _refuse_codec(ir)
    _check_host_keys(ir)

    _refuse_fault_tests(ir)

    # item 421 F6: secret mode is a pure function of the IR (does it declare a
    # `Secret[T]`?), saved/restored so a caller emitting several documents is
    # not left in secret mode by a previous one.
    saved_secret = _SECRET_MODE
    _SECRET_MODE = _declares_secret(ir)
    # issue #2009: the host-map journal is a pure function of the IR (does a
    # lifecycle test assert no residue?), saved/restored for the same reason
    # secret mode is: a caller emitting several documents must not be left in
    # journal mode by a previous one.
    saved_journal = _JOURNAL_MODE
    _JOURNAL_MODE = _journal_readable(ir)
    global _UI_EXTERNS, _UI_SCOPES
    saved_ui = (_UI_EXTERNS, _UI_SCOPES)
    _UI_EXTERNS, _UI_SCOPES = _ui_transaction_facts(ir)
    try:
        version = ir.get("ir_version")
        if version == 1:
            return _emit_v1(ir)
        if version == 2:
            return _emit_v2(ir)
        if version == 3:
            return _emit_v3(ir)
    finally:
        _SECRET_MODE = saved_secret
        _JOURNAL_MODE = saved_journal
        _UI_EXTERNS, _UI_SCOPES = saved_ui
    raise EmitError(
        f"unsupported ir_version: {version!r} — the Rust backend targets "
        f"ir_version 1, 2 (realms), and 3 (types/functions/match)"
    )


def cargo_toml(name: str = "revl_components") -> str:
    """A minimal Cargo.toml for the emitted crate.

    `serde_json` carries `preserve_order`. stdlib/value.rvl's `@rs` accessors
    box a `serde_json::Value`, and `value_keys` / `value_children` over a record
    read the host map in INSERTION order — which serde_json preserves only with
    that feature (its default map is a `BTreeMap`, i.e. sorted). Every emitted
    crate that walks an erased `Value` — a self-hosted emitter reading the
    backend IR is the whole point of the erasure — needs it, and stdlib/json.rvl
    needs the same for `json_stringify`'s canonical key order (the `@py` body is
    `json.dumps` without `sort_keys`, so insertion order IS canonical).
    Measured, not assumed: without it 10 of the 34 documents in
    tests/fixtures/emit_rust_corpus emit rust that differs from the reference's
    when the self-hosted rust emitter is RUN natively (the record-shaped ones —
    records/variants/services/config), because a record's fields come back
    sorted rather than in document order.
    """
    return (
        "[package]\n"
        f'name = "{name}"\n'
        'version = "0.1.0"\n'
        'edition = "2021"\n'
        "\n"
        "[dependencies]\n"
        'cordis = { package = "cordis-rs", version = "0.6" }\n'
        'serde = { version = "1", features = ["derive"] }\n'
        'serde_json = { version = "1", features = ["preserve_order"] }\n'
    )


def _main(argv: list[str]) -> int:
    # item 322 Slice 2: `--record` wires the witnessed teardown to a durable WAL
    # sink (mirrors backends/go/emit.py's flag). Off by default -> byte-identical.
    args = [a for a in argv[1:] if a != "--record"]
    record = "--record" in argv[1:]
    if len(args) != 1:
        print("usage: python3 emit.py <ir.json|-> [--record]", file=sys.stderr)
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
        rendered = emit(ir, record=record)
    except EmitError as error:
        print(f"error: {error}", file=sys.stderr)
        return 1
    sys.stdout.write(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(_main(sys.argv))

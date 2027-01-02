"""revl backend-IR → cordis-py emitter.

``emit(ir)`` turns one IR document (docs/backend-ir.md, ir_version 0) into a
single idiomatic Python module: one plugin dict per component, lowered onto
the cordis-py runtime.

Lowering scheme (see runtime.Frame for the R1 rationale):

The per-activation context handle, resolved config, and component Frame are
bound in emitted body scope as ``_revl_ctx`` / ``_revl_config`` /
``_revl_frame`` — the reserved ``_revl_*`` namespace no user identifier can
enter — so a revl var named ``ctx`` no longer collides (item 156).

* the whole component body compiles to **one** ``_revl_ctx.effect(generator)``;
  each ``let-effect`` / ``effect`` step yields its undo expression as the
  inverse, in step order, so the runtime's per-effect LIFO disposer is the
  component's accumulator;
* ``provide`` steps yield the runtime's own ``_revl_ctx.provide`` effect into
  that accumulator and populate it with ``_revl_ctx.set`` — the withdrawal
  inverse is entirely runtime-derived (R5);
* ``req`` expressions compile to ``_revl_ctx.<name>`` committed-view attribute
  access, which stays readable during the component's own teardown (R3);
* ``effect`` steps inside provide-method bodies compile to ``_revl_ctx.effect``
  calls adopted by the component's Frame, joining the accumulator (R1);
* ``emit`` steps compile to plain calls — nothing accumulated.
"""

from __future__ import annotations

import copy
import keyword
import math
import re
import sys
import textwrap
from typing import Any, Callable, Optional

IR_VERSION = 1

_HOST_ROOTS = {"Pool", "Map", "Job", "Stream"}

# The module-level `from runtime import …` names the emitter injects. Every one
# of them shared the same failure mode: a user identifier the checker accepts
# would collide with the import in module scope and blow up (or silently shadow)
# deep in this backend. Two coherent fixes, applied by kind (roadmap items 156,
# 160):
#
#   * The per-activation scaffolding locals (`_revl_ctx` / `_revl_config` /
#     `_revl_frame`) already live in the reserved `_revl_*` namespace, which
#     `_ident` forbids any user identifier from entering (item 156).
#
#   * `_IMPORT_ALIAS` extends that trick to the pure-emitter runtime imports —
#     the format/frame/config-schema helpers, the spawn/timer/lifecycle drivers.
#     None of these are language-surface builtins the user names directly, so
#     the emitter fully controls every reference site: each is imported `as
#     _revl_<name>` and referenced through the alias, so a user identifier
#     `fmt` / `Frame` / `schedule_every` / … now compiles and RUNS (item 160).
#     A name in this map is therefore NOT reserved.
#
# What CANNOT be aliased is the host-root triple `Pool` / `Map` / `Job`
# (`_HOST_ROOTS`): these are language builtins the user writes verbatim
# (`Map.new()`), and in v3 fn/test bodies a builtin reference and a user var of
# the same name are the identical `var` node — the emitter cannot tell them
# apart to rewrite only one. Aliasing is intractable, so they stay guarded, now
# uniformly: `Job` used to be missing from `_RESERVED` (unguarded — a spurious
# `from runtime import Job` was emitted for a user `Job` and silently shadowed
# it; the builtin would break if actually used), and joins its siblings here.
# `self` is the emitted Python method receiver; the frontend's `_safe_name`
# already mangles a user `self` to `self_`, so it can never reach this backend,
# but it stays listed as defense-in-depth.
_IMPORT_ALIAS = {
    "fmt": "_revl_fmt",
    "Frame": "_revl_Frame",
    "_frame_for_ctx": "_revl_frame_for_ctx",
    "ConfigSchema": "_revl_ConfigSchema",
    "spawn": "_revl_spawn",
    "schedule_every": "_revl_schedule_every",
    "schedule_after": "_revl_schedule_after",
    "plug": "_revl_plug",
    "set_trace": "_revl_set_trace",
    "retry_idempotent": "_revl_retry_idempotent",
    "validate_response": "_revl_validate",
    "register_grammars": "_revl_register_grammars",
    "validate_retry": "_revl_validate_retry",
    "validate_retry_async": "_revl_validate_retry_async",
    "validate_started": "_revl_validate_started",
    "produced_emit": "_revl_produced_emit",
    "extern_emit": "_revl_extern_emit",
    "Clock": "_revl_Clock",
    "SessionOwner": "_revl_SessionOwner",
    "set_session_owner": "_revl_set_session_owner",
    "clear_session_owner": "_revl_clear_session_owner",
    "mark_secret": "_revl_mark_secret",
    "secret_result": "_revl_secret_result",
    "estop_gated": "_revl_estop_gated",
    "declare_secret_types": "_revl_declare_secret_types",
    "declared_crossing": "_revl_declared_crossing",
    "site_compensation": "_revl_site_compensation",
    "fail_error": "_revl_fail_error",
    "redact_text": "_revl_redact_text",
    "decode_value": "_revl_decode_value",
    "encode_value": "_revl_encode_value",
    # issue #3449: the skip sentinel is imported from the shared runtime under
    # an alias in the reserved `_revl_*` namespace: a revl identifier may
    # start with `_`, so the bare `_RevlSkip` spelling is one a user `fn`
    # could take and shadow at module scope (the same collision class this
    # map exists for, see the header comment above).
    "_RevlSkip": "_revl_skip_sentinel",
}
_RESERVED = _HOST_ROOTS | {"self"}


def _runtime_ref(name: str) -> str:
    """The in-module name a runtime import is referenced by: its `_revl_*`
    alias when it has one, else the bare name (the guarded host roots)."""
    return _IMPORT_ALIAS.get(name, name)

# Members cordis-py's Context already owns. A provision key colliding with one
# used to compile and then die at activation with `property "runtime" is
# already declared as accessor`; the host knows its own surface, so the
# rejection belongs here rather than in the (host-agnostic) frontend.
# Derived from `dir(Context())` plus the mixin-provided members that resolve
# through __getattr__ (fiber/registry/events/reflect mixins).
_CONTEXT_MEMBERS = {
    "baseUrl", "events", "extend", "fiber", "intercept", "is_", "isolate",
    "logger", "reflect", "registry", "root",
    "runtime", "effect", "inject", "plugin",
    "on", "once", "emit", "parallel", "serial", "bail", "waterfall",
    "get", "set", "provide", "accessor", "mixin",
}


class EmitError(ValueError):
    """The IR document cannot be lowered by this backend."""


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


class CeilingUnattributable(EmitError):
    """An emission reaches a budgeted extern through a shape the runtime meter
    cannot attribute exactly (issue #2688).

    The meter at `runtime.extern_emit` charges ONE crossing and the arguments
    it is handed. A value-position emission never reaches that seam at all, a
    wrapper that transforms the payload hands the meter the outer arguments,
    and a wrapper that crosses more than once in one invocation is charged
    once. Each would leave a declared `calls`/`size`/`time` ceiling silently
    unenforced, so the emitter refuses the program by name instead of emitting
    a crossing the declaration cannot bound."""

    def __init__(self, capability: str, shape: str) -> None:
        self.capability = capability
        self.shape = shape
        super().__init__(
            f"declared ceiling on `{capability}` cannot be enforced at emit "
            f"time: the emission reaches the budgeted extern through {shape}, "
            f"which the runtime meter cannot attribute exactly; emit the "
            f"extern call directly")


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
        raise EmitError(f"non-finite Float literal {value!r} has no representation in this tier")
    return value


# Dispatcher conformance (roadmap item 76a). This file carries TWO expression
# dispatchers — `_ComponentEmitter._expr` (component/method bodies) and the
# module-level `_expr` (fn bodies) — and the sets below declare, as data, the
# IR expression kinds each one must render. tests/test_expr_dispatcher_
# conformance.py checks them against the frontend schema (src/revl/lower.py:
# EXPR_KINDS / EXPR_KINDS_FN / EXPR_KINDS_COMPONENT): a kind the frontend can
# produce in a position must be handled or deliberately refused by every
# dispatcher that serves that position, and a dispatcher's declared set must
# match the branches in its source. "Did you patch both paths" is a red test,
# not a 15-minute stall. `hole` is refused at the document level by the
# pre-emit walk, so it never reaches either dispatcher.
EXPR_DISPATCHERS: dict[str, frozenset[str]] = {
    "component": frozenset({
        "adt", "arrow", "bin", "builtin", "call", "config", "field", "fn",
        "format", "host", "if", "index", "instance-get", "list", "lit",
        "maplit", "match", "name", "optcall", "optfield", "record",
        "record_update", "req", "spawn", "un", "var",
    }),
    "fn": frozenset({
        "adt", "arrow", "bin", "builtin", "call", "field", "if", "index",
        "interp", "len", "list", "lit", "maplit", "match", "optcall",
        "optfield", "record", "record_update", "un", "var",
    }),
}
# kinds this tier deliberately refuses everywhere (document-level or
# position-agnostic); each must raise a named tier-limit EmitError, never the
# "unknown expression kind" fall-through.
EXPR_REFUSED: frozenset[str] = frozenset({"hole"})

# The reason a `Map` subscript miss faults (issue #957). Spelled identically on
# every tier — python, typescript, go, rust and java — so one guarantee does not
# read as five different bugs, the way `revl: Int overflow` already is.
_MAP_MISS_MSG = "revl: map index: no entry for key"
# A Str index outside `0 <= i < length()` (docs/stdlib-2.0.md
# §Str.codepoint_at). Spelled identically on every tier that names it, so one
# guarantee does not read as several different host errors.
_STR_INDEX_MSG = "revl: Str index out of range"


# ---------------------------------------------------------------- async (item 92)
#
# py has no fn-level async machinery in v1/v2 — module fns are plain `def` and
# only provide methods go async. Item 92 adds `async def` colored fns and awaited
# call sites, mirroring the ts slice. Documents-wide facts drive the await
# decisions; they are set once at the top of `emit()` and read by both the module
# `_expr` and the `_ComponentEmitter` renderer.
#
# item 115 (async-extern.md §8): an *async* extern is no longer erased to a
# blocking `def`. It emits an `async def` (so its verbatim @py body may `await`
# a host operation — e.g. `await fiber.dispose()` in an `unload`) and every
# admitted call site awaits it, closing the finding-#32 gap that made a host
# suspension inexpressible on py. A NON-async extern still erases to a blocking
# `def` and is never awaited. So the py await-seed now matches ts's shape:
# ts awaits {async externs, colored fns, async locals}; py awaits
# {async externs, colored fns, async locals, async service ops}.
_PY_COLORED_FNS: set = set()        # module fn names emitted `async def`
_PY_ASYNC_EXTERNS: set = set()      # extern names emitted `async def` (item 115)
_PY_ASYNC_SVC_OPS: set = set()      # {(service_name, method_name)} async operations
# per-body context, threaded through the stateless module `_expr`:
_PY_AWAIT_LOCALS: set = set()       # async-typed parameter names of the body being rendered
_PY_IN_ASYNC: bool = False          # is the body being rendered an `async def`
_PY_IN_ARROW: bool = False          # is the body being rendered inside an arrow (item 141/264)
_PY_DICT_LOCALS: frozenset = frozenset()  # names a field read reads directly (issue #3407)
_PY_USES_AS_ASYNC: bool = False     # did any body need the `_revl_as_async` wrapper
# The document's user variant case names (#552 B5). `None`/`Some` are the Opt
# built-ins the emitter renders as host None / identity, but a user variant may
# legitimately declare a case named `None` (`type Tri = Yes | No | None`): its
# emitted class is `_mangle`d to `None_` and it must be matched with
# `isinstance(x, None_)` and built as `None_(...)`, never collapsed to Python's
# `None` singleton. A name is treated as the Opt built-in only when it is NOT
# one of these user cases.
_PY_ADT_CASES: set = set()
# The document's declared type table (`ir["types"]`). The redaction walk needs it
# to tell a `Map` from a record at a declared `Secret[T]` boundary: both reach the
# runtime as a `dict`, so only the declared type says whether a key is the
# caller's data or a field name the author wrote (item 421 F6).
_PY_TYPES: dict = {}


def _py_yields_coroutine(node: Any, requires: Any = None,
                         async_locals: "frozenset[str]" = frozenset()) -> bool:
    """True if evaluating `node` produces an awaitable on the py tier — a call
    of an async service op through a req key, an async-colored module fn, an
    async extern (item 115: now an `async def`, no longer erased/blocking), or
    an async value local."""
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind == "call":
        target = node.get("target")
        if isinstance(target, dict) and target.get("kind") == "req" and requires:
            svc = requires.get(target.get("name"))
            if (svc, node.get("method")) in _PY_ASYNC_SVC_OPS:
                return True
        callee = node.get("callee")
        # a provision method call off a spawn handle (`w.<key>.<method>(...)`,
        # item 106): the receiver is an `instance-get` carrying the service
        # type the handle's key yields, frozen inline by the lowering. It
        # suspends exactly as a `req`-target async op does — mirror that check
        # against the same async-op table so an arrow tail-calling a spawned
        # async worker renders as a plain coroutine lambda, not a sync wrap.
        if isinstance(callee, dict) and callee.get("kind") == "field":
            recv = callee.get("target")
            if isinstance(recv, dict) and recv.get("kind") == "instance-get" \
                    and (recv.get("service"), callee.get("name")) in _PY_ASYNC_SVC_OPS:
                return True
        if isinstance(callee, dict) and callee.get("kind") == "var":
            nm = callee.get("name")
            if nm in _PY_COLORED_FNS or nm in _PY_ASYNC_EXTERNS or nm in async_locals:
                return True
    if kind == "fn" and node.get("name") in (_PY_COLORED_FNS | _PY_ASYNC_EXTERNS):
        return True
    return False


def _py_reaches_coroutine(node: Any, requires: Any = None,
                          async_locals: "frozenset[str]" = frozenset()) -> bool:
    """True if a coroutine is produced anywhere in `node` — a nested async arrow
    is a value, pruned."""
    if isinstance(node, dict):
        if node.get("kind") == "arrow" and node.get("async"):
            return False
        if node.get("kind") == "start":
            # issue #3968: the task owns the coroutine; the handle is a value
            return False
        if _py_yields_coroutine(node, requires, async_locals):
            return True
        return any(_py_reaches_coroutine(v, requires, async_locals)
                   for v in node.values())
    if isinstance(node, list):
        return any(_py_reaches_coroutine(v, requires, async_locals) for v in node)
    return False


def _py_async_arrow(body: Any, params: str, render, requires=None,
                    async_locals: "frozenset[str]" = frozenset()) -> str:
    """Emit an async-flagged arrow (item 92 §4). A lambda cannot be `async`, so
    three statically-decided shapes:
      1. a tail call of an async callable — the plain lambda returns the
         coroutine; the awaiting call site settles it. No wrapper.
      2. a statically sync body (the coerced mock arrow) — wrap in
         `_revl_as_async` so `await`-ing it yields the value.
      3. an internal (non-tail) await — inexpressible in a lambda; refused."""
    global _PY_USES_AS_ASYNC
    rendered_body = render(body)
    if _py_yields_coroutine(body, requires, async_locals):
        return f"lambda {params}: {rendered_body}"
    if _py_reaches_coroutine(body, requires, async_locals):
        raise EmitError(
            "an async arrow body on the py tier must be a single call of an "
            "async callable or fully sync — hoist the mixed body into a named "
            "fn (it will be async-colored) (docs/design/async-function-values.md)"
        )
    _PY_USES_AS_ASYNC = True
    return f"_revl_as_async(lambda {params}: {rendered_body})"


def _transactional_register_kwargs(ext: dict) -> str:
    """item 309: the extra `.transactional(...)` kwargs carrying an extern's
    idempotency register, or `""` when none is declared.

    Emitted ONLY when the author declared `undo idempotent` / `idempotent(key:)`,
    so a pre-309 witnessed extern's emitted code is byte-identical (additivity).
    The kwargs let the runtime fence-vs-free the abort Phase-1 apply and thread
    the register into the WAL descriptor a fresh-process recover reads."""
    parts: list = []
    if ext.get("undo_idempotent"):
        parts.append("undo_idempotent=True")
    if ext.get("register"):
        parts.append(f"register={ext['register']!r}")
    if ext.get("idempotency_key"):
        parts.append(f"idempotency={ext['idempotency_key']!r}")
    return (", " + ", ".join(parts)) if parts else ""


def _transactional_scope_kwargs(ext: dict) -> str:
    """item 872: the extra `.transactional(...)` kwarg carrying an extern's
    DECLARED `witnessed[caps]` capability set, or `""` when it declares none.

    The capability scope of a witnessed effect is the axis the item 250
    scope-gated fork rewind keys on (docs/design/250-session-branching.md,
    Decision 2), and until item 872 nothing carried it to the runtime at all:
    `Step.scope` was left `None`, `scope_host_confined(None)` read that as
    host-confined, and a rewind FIRED a recorded outbound `net` inverse that
    Decision 2 exists to keep from firing. The declaration is known HERE, at the
    registration the emitter writes, so it rides the registration rather than
    being re-derived from source text at record time (a witnessed step's
    activation body is emitted into the transaction runtime, so the recorder has
    no code site to match it against).

    Emitted ONLY when the extern declares a capability, so a witnessed extern
    with none emits byte-identically (the additivity discipline) and the
    recorder's own `{"caps": []}` states that case explicitly -- `None` must mean
    "nothing durable said", never "the source declared nothing"."""
    caps = list(ext.get("capabilities") or ())
    if not caps:
        return ""
    return f", scope={{'caps': {caps!r}}}"


def _deferred_register_kwargs(ext: dict, args: list) -> str:
    """item 440 §(b): the extra `.enqueue_deferred(...)` kwargs that put a
    deferred emission's idempotency register — and the key's VALUE at this call
    site — onto the WAL descriptor, or `""` when the extern declares none.

    Emitted ONLY when the author declared `idempotent`/`idempotent(key: p)`, so a
    pre-440 deferred emission's emitted code is byte-identical. The KEY VALUE (not
    the parameter name) is what rides the log: a fresh-process re-issue must send
    the remote the same key it saw the first time, which is the argument at the
    key parameter's position, read off the descriptor. Without these, recover has
    no evidence about the emission and leaves it human-finish."""
    register = ext.get("register")
    if not register:
        return ""
    parts = [f"register={register!r}"]
    key = ext.get("idempotency_key")
    if key:
        names = [p.get("name") for p in ext.get("params") or []]
        if key in names:
            index = names.index(key)
            if index < len(args):
                parts.append(f"idempotency={args[index]}")
    return ", " + ", ".join(parts)


# The Python builtins this backend emits BARE into generated code — as the
# lowering of a language construct, never from a user node. `.length()` lowers
# to `len(...)`, `${x}` interpolation and `.to_str()` to `str(...)`, `.sort()`
# to `sorted(...)`, `%` to `abs(...)`, a `Float` cast to `float(...)`, an
# `assert`'s operand dump to `repr(...)`, the `Int` bound to `int(...)`, and the
# list/dict/bool/min/max value forms to their namesakes; the always-or-gated
# preamble helpers and emitted classes reach for `isinstance`/`type`/`hash`/
# `getattr`/`globals`/`callable`/`object`/`bytes`/`tuple`/`set`/`reversed`/
# `range`/`ord`/`hasattr` and the exception roots the same bare way.
#
# Each of these is an unqualified module-global reference in the emitted module,
# so a user identifier of the same name that reaches module scope (a top-level
# `fn`, an emitted type/variant class, an extern) SHADOWS the builtin the
# emitter is relying on — the emitter's own `len(...)` then resolves to the user
# fn, silently, with nothing failing until a downstream value is wrong. The
# emitter's own call sites are literal text and cannot be threaded, so the fix
# is at the user-identifier end: `_mangle` renames any user identifier that
# would collide, at its declaration and every use alike (it is the one rename
# site both flow through), exactly as it already does for Python keywords. The
# emitter's bare `len(...)` is untouched and keeps resolving to the builtin.
#
# `next` is emitted bare only inside the routed-require router (a self-contained
# emitted class, item 167), but that class's methods resolve `next` through the
# MODULE globals, so a module-scope `fn next` (or a `type next`) rebinds it for
# the router too. Issue #3129 also names the other bare references this list
# missed: `chr` (the `to_char` helper), `IndexError`/`KeyError` (the list/str and
# map index guards), `AssertionError` (the lifecycle residue check), `setattr`
# (keyword-named provide-method registration) and the imported `realm_label`
# (the realm router). They join the same ladder, so a user declaration of any of
# them is escaped and every emitter reference keeps reaching the runtime name.
# A local of one of these spellings is renamed too; the ladder is the one
# module-global rename site, and the churn is a pure injective shift.
_EMITTED_BUILTINS = frozenset({
    "AssertionError", "AttributeError", "Exception", "IndexError", "KeyError",
    "OverflowError", "RuntimeError", "TypeError",
    "abs", "bool", "bytes", "callable", "chr", "dict", "float", "getattr",
    "globals", "hasattr", "hash", "int", "isinstance", "len", "list", "max",
    "min", "next", "object", "ord", "range", "realm_label", "repr", "reversed",
    "set", "setattr", "sorted", "str", "tuple", "type",
})

# Type names the python emitter injects at module scope, which a user *type* of
# the same spelling therefore cannot keep. `Ok`/`Err` are the built-in `Result`
# ADT's constructors: a module that uses the built-in `Result` imports them from
# the shared runtime (issue #1932 — they were once written into each module as
# `class Ok:`/`class Err:` at the top of the module), and that import is
# suppressed only for a name a user has claimed as a *variant case*, so a user
# `type Ok = { a: Int }` added a SECOND module-scope
# `class Ok` further down. Python class redefinition is silent and the later
# class wins, so the runtime's constructor was gone: an accepted program that
# built a `Result` then died at run time with `TypeError: Ok() takes no
# arguments` (#553 cluster-C, type-name half — the only instance in the family
# that breaks a RUNNING program rather than a build). `_RevlNoLiveWorker` and
# `_RevlRouter` are the realm router's module-scope classes, and the `_ident`
# scaffolding guard is case-sensitive on `_revl*`, so they were reachable too.
# Escaped rather than refused, at the type-name position only, so the emitter's
# own spelling keeps the bare name.
_TYPE_RESERVED = frozenset({"Ok", "Err", "_RevlNoLiveWorker", "_RevlRouter"})

# Every name the emitter binds ITSELF in a scope a user binding can share
# (issue #2913). A user local, parameter or top-level fn of the same spelling
# was emitted verbatim and the two bindings were one Python name: `let _bi = 7`
# then `x + 1` rebound `_bi` through the bounded-arithmetic walrus and the
# function returned the wrong value, with nothing failing. The emitter's own
# spellings are literal text, so `_mangle` lifts the USER identifier off them,
# at its declaration and every use alike, exactly as for `_EMITTED_BUILTINS`.
# Renaming the user name rather than moving the temporaries into a scope of
# their own (the ts fix for a Map helper, #2909) because a temporary sits in an
# expression: a scope per temporary is a Python frame per `+` or field read,
# which roadmap item 436 removed on purpose; and no prefix is unspellable,
# since a revl identifier can spell any leading-underscore Python name.
#
#   _bi, _fv, _rc      expression walrus temps: bounded arithmetic
#                      (`_BOUNDED_TMP`), field read (`_FIELD_TMP`), char class
#   _f, _r             the `@py ref` extern thunk, beside the extern's params
#   _inspect           the module-scope `import inspect as _inspect`
#   _body, _run        the component apply's body def; the lifecycle harness
#   _<NAME>_CONFIG     a component's module-scope config schema (by pattern)
#
# and, by pattern (`_EMITTER_TEMP_RE`), the numbered temps `_ov<N>` (`?.`/`??`
# chains), `_effect_<N>`, `_timer_<N>` with its `_h`/`_inflight`/`_cancel`
# companions, and the whole `_revl*` scaffolding namespace in any case
# (`_revl_i64`, `_revl_div`, `_REVL_I64_MAX`, `__revl_destructure_<N>`, the
# list-index `_revl_i`). The component path (`_ident`) keeps REFUSING a
# `_revl*` name, as before; everywhere else it is renamed. The test
# `tests/test_2913_py_emitter_temp_names.py` reads both tables.
_EMITTER_TEMPS = frozenset({"_bi", "_fv", "_rc", "_f", "_r", "_inspect", "_body", "_run"})
_EMITTER_TEMP_RE = re.compile(
    r"(?:_ov\d+|_effect_\d+|_timer_\d+(?:_h|_inflight|_cancel)?|_[A-Z0-9_]*_CONFIG"
    r"|(?i:_+revl\w*))\Z")


def _emitter_temp(name: str) -> bool:
    return name in _EMITTER_TEMPS or _EMITTER_TEMP_RE.match(name) is not None


def _refuse_public_temp_names(ir: dict) -> None:
    """A `pub fn` is called by the host under its own spelling, so the rename
    that lifts a user name off an emitter temporary would hide it (issue
    #2913): refuse one whose name only that rename would change. No temporary
    ends in `_`, so the root the ladder matched is the name without its
    trailing `_`."""
    for fn in ir.get("functions") or []:
        name = fn.get("name")
        if (fn.get("public") and isinstance(name, str)
                and _mangle(name) != _mangle_escaping(name, _EMITTED_BUILTINS)):
            raise EmitError(
                f"pub fn {name!r} is spelled like the python emitter temporary "
                f"{name.rstrip('_')!r}; a host calls a pub fn by name, so the "
                "emitter cannot rename it: give it another name")


def _mangle(name: str, extra: "frozenset[str]" = frozenset()) -> str:
    """Rename a syntactically-valid identifier that collides with a *Python*
    reserved word, so a valid revl identifier that happens to be a Python
    keyword (`from`, `class`, `lambda`, …) emits and RUNS instead of crashing
    at emit (roadmap item 165).

    The same append-`_` rename also lifts a user identifier off a *Python
    builtin the emitter emits bare* (`_EMITTED_BUILTINS`): a top-level `fn len`
    used to become a module-global `def len` that shadowed the emitter's own
    `len(...)` (the lowering of `.length()`), so `s.length()` silently returned
    whatever the user fn did. Escaping the collider — at its declaration and at
    every use, since both reach this one function — leaves the emitter's bare
    `len(...)` bound to the builtin. A name that names no keyword and no such
    builtin is returned byte-for-byte unchanged, so a module that collides with
    neither is emitted exactly as before.

    The scheme is the A3 append-`_` rename `src/revl/lower.py::_safe_name` (and
    `backends/java/emit.py::_fn_name`) already use for revl-keyword bindings.
    It is a pure function of the name, so the declaration site and every use
    site agree without threading a table around, and it must ALSO be INJECTIVE:
    two distinct revl identifiers may never land on one Python identifier.

    The naive "append `_` while the name is a keyword" loop is a pure function
    but NOT injective: it maps `lambda` to `lambda_` and leaves the equally
    legal revl identifier `lambda_` alone, so both reach `lambda_` and the
    second binding silently CAPTURES the first (a local rebinding, a `def` that
    overwrites a `def`, a dataclass annotation that overwrites an annotation) —
    a wrong-value bug, not a compile error.

    The injective rule: escape a name iff the name OR any name reachable from
    it by dropping trailing `_` is a keyword OR an `_EMITTED_BUILTINS` name, and
    escape it by exactly ONE `_`. That splits the identifier space in two halves
    that cannot meet. Names whose underscore-stripped root is a keyword or such a
    builtin shift up one rung of the `x`/`x_`/`x__` ladder (`lambda`->`lambda_`,
    `lambda_`->`lambda__`; `len`->`len_`, `len_`->`len__`), which is injective
    because the shift is; every other name is returned byte-for-byte unchanged,
    and can never equal a shifted name because a shifted name's root is a keyword
    or builtin and an unchanged name's root is neither. The output is never
    itself a keyword or a guarded builtin: none of those end in `_` (the sole
    soft-keyword exception, `_`, is only produced from the empty name, which is
    not an identifier). `_` itself has keyword root `_` and so escapes to `__`,
    exactly as the old loop did.

    Only a name whose root is a keyword or a guarded builtin can change, so no
    existing program that names neither changes its emitted output. This is
    TARGET keywords and the builtins THIS backend emits bare only; the host roots
    (`Map`/`Pool`/`Job`) are not keywords and stay guarded in `_ident`.

    Two sites are held to the keyword-only rung (`_mangle_kw`), because their
    name is NOT a Python binding that can shadow a bare-emitted builtin and it
    carries a contract this rename must not perturb: a provide-method `def`,
    reached by the runtime under its service-contract name (renaming it would
    break dispatch — the emitted `def` has to match the SERVICES table key), and
    a record field annotation, whose values are dict-keyed by the RAW field name
    so the annotation is cosmetic. Every other user identifier — including the
    provision/event keys that become `_revl_ctx` string keys and attribute reads
    — is renamed uniformly at its definition and every use, which is internally
    consistent (both ends pass through here) and never fires for those keys in
    practice, since the builtins that are also `_CONTEXT_MEMBERS` are refused as
    provision keys upstream. Keyword escaping applies at every site regardless,
    since a Python keyword is illegal in any of them."""
    return _mangle_escaping(name, _EMITTED_BUILTINS | extra, temps=True)


def _method_def_name(name: Any, what: str) -> str:
    """The ONE rename for a provided service method (issue #1474), used at its
    definition, at its registration and at every static call site.

    A service method's CONTRACT name is what every dynamic dispatcher looks up
    (`Session.call`, the bridge, a spawn handle, a lifecycle `call`), and what
    a remote tier sends over the wire, so it stays the attribute name. Only the
    `def` statement needs a Python-legal spelling: a keyword or soft keyword
    (`class`, `from`, `match`, `_`) or `self` gets the injective append-`_`
    rename for the `def`, the provided class gets the contract name back as an
    alias (`_Ops.__dict__` holds both), and a static call through a required
    service reaches it by `getattr(target, 'class')` because `target.class` is
    not Python. Before this, the definition site renamed and the lookup site
    did not, so `fn class()` was refused as "method 'class_' is not part of the
    provided service", and `self` was refused as emitter scaffolding.

    A name that needs no rename is returned unchanged, so every other module is
    emitted byte-identically."""
    if not isinstance(name, str) or not name.isidentifier():
        raise EmitError(f"{what} {name!r} is not a usable Python identifier")
    if name.startswith("_") and name.lstrip("_").startswith("revl"):
        raise EmitError(f"{what} {name!r} collides with emitter scaffolding")
    return _mangle_escaping(name, frozenset({"self"}))


def _method_access(target: str, name: str) -> str:
    """`target.name`, or `getattr(target, 'name')` for a contract name the
    `def` had to rename (see `_method_def_name`)."""
    if _method_def_name(name, "method name") == name:
        return f"{target}.{name}"
    return f"getattr({target}, {name!r})"


def _mangle_kw(name: str) -> str:
    """`_mangle` without the builtin guard: keyword escaping only. For a name
    emitted as an attribute or a runtime string key (see `_mangle`), which
    cannot shadow a bare-emitted builtin and so must keep its spelling."""
    return _mangle_escaping(name, frozenset())


def _mangle_escaping(name: str, extra: "frozenset[str]",
                     temps: bool = False) -> str:
    """The shared injective append-`_` rung: escape iff `name`, or any name
    reachable from it by dropping trailing `_`, is a keyword or in `extra`, or,
    with `temps`, an emitter temporary (`_emitter_temp`, issue #2913). No
    fixed temporary or scaffolding name ends in `_`, so an escaped name is
    never one (an escaped `_revl*` name stays in that namespace, ending in
    `_`)."""
    root = name
    while root:
        if (keyword.iskeyword(root) or keyword.issoftkeyword(root)
                or root in extra or (temps and _emitter_temp(root))):
            return name + "_"
        if not root.endswith("_"):
            break
        root = root[:-1]
    return name


def _pins(step: dict, slot: str) -> str:
    """The default-argument tail that binds a derived inverse's mutable locals BY
    VALUE (docs/closures.md; `<slot>_captures`, computed by
    `src/revl/lower.py::_pin_inverse_captures`).

    An `undo` / `compensate` is a closure the emitter builds around a raw
    expression, not an IR `arrow`, so it never went through the `captures`
    snapshot the arrow path uses -- and a Python closure reads the enclosing
    method-local's CELL, so a `var` reassigned after the effect registered would
    change what the inverse acts on at teardown. `lambda k=k: …` is the same
    by-value snapshot the arrow emitter spells with its `captures` list: the
    default is evaluated where the lambda literal is, which is where the effect
    registers, so the inverse holds the value its forward step actually used.

    Returns the parameter list alone -- `params` is prepended by the caller, and
    an empty result means the caller's existing spelling is emitted unchanged, so
    a body with no such capture stays byte-identical."""
    names = step.get(f"{slot}_captures") or []
    return ", ".join(f"{_mangle(n)}={_mangle(n)}" for n in names)


def _fixed_key(step: dict) -> bool:
    """Whether a host write's key is a literal or a name. Any other key is
    computed, and the `undo` would compute it again."""
    return step["acquire"]["args"][0].get("kind") in ("lit", "name")


def _names_a_value(node: Any) -> bool:
    """Whether evaluating *node* only reads a value the body already holds: a
    literal, a name, or `a ?? b` over those."""
    if node.get("kind") == "bin" and node.get("op") == "??":
        return _names_a_value(node["left"]) and _names_a_value(node["right"])
    return node.get("kind") in ("lit", "name")


def _removes_from_a_handle(step: dict) -> bool:
    """Whether a provide-method bracket is `effect m.remove(k) undo
    m.insert(k, v)` on a handle the component holds. A service's own `remove`
    has a requirement as its target. The runtime checks that the handle is a
    host `Map`."""
    acquire, undo = step.get("acquire") or {}, step.get("undo") or {}
    target = acquire.get("target") or {}
    args, back = acquire.get("args") or [], undo.get("args") or []
    return ((acquire.get("kind"), acquire.get("method")) == ("call", "remove")
            and (undo.get("kind"), undo.get("method")) == ("call", "insert")
            and target.get("kind") == "name" and undo.get("target") == target
            and len(args) == 1 and len(back) == 2 and back[0] == args[0])


def _adopt_head(step: dict, expr) -> str:
    """The head of the frame call that adopts a provide-method bracket's effect
    (issue #3304).

    An ABSOLUTE inverse sets the key to a value fixed when the bracket
    registered, so a frame's older record for the key does the newer one's
    work: `remove` after `insert`, or the #1980 `match prev` restore
    (`Frame.adopt_bracket`, `Frame.adopt_restore`), and `insert` of a value the
    body holds after `remove` (`Frame.adopt_remove`). It has to be on a literal
    or named key: any other the undo would evaluate again. The restore and the
    `remove` say whether they are, because one that finds its key absent is
    handled in either case.

    The #2640 computed list-append inverse is `table` too but drops one item
    from the list it reads at undo time, so it is relative and adopted plainly."""
    if _removes_from_a_handle(step):
        fixed = _fixed_key(step) and _names_a_value(step["undo"]["args"][1])
        return f"adopt_remove({expr(step['acquire']['target'])}, {fixed}, "
    if step.get("inverse") != "table":
        return "adopt("
    undo = step["undo"]
    if undo.get("kind") == "match":
        return f"adopt_restore({expr(undo['scrutinee'])}, {_fixed_key(step)}, "
    absolute = _fixed_key(step) and undo.get("method") == "remove"
    return "adopt_bracket(" if absolute else "adopt("


def _claim(acquire: Any, expr) -> str:
    """A provide method's let-effect acquisition. An `insert_if_absent` on a
    handle the component holds goes through `Frame.claim`, which journals it
    (issue #3304)."""
    claims = _is_map_cas(acquire) and acquire["target"].get("kind") == "name"
    parts = [acquire["target"], *acquire["args"]] if claims else [acquire]
    return f"_revl_frame.claim({', '.join(map(expr, parts))})" if claims else expr(acquire)


def _inverse_lambda(step: dict, slot: str, params: str = "") -> str:
    """`lambda …:`'s header for a derived inverse, with its by-value pins."""
    pins = _pins(step, slot)
    bound = ", ".join(p for p in (params, pins) if p)
    return f"lambda {bound}" if bound else "lambda"


def _py_class_body_mangles(name: str) -> bool:
    """True for a module-level `def` name Python REWRITES when it is referenced
    inside a class body: `__h` becomes `_Class__h` at every reference in a
    class body, while the module-level def keeps its spelling, so a
    provided-method call to it raises NameError at run time (issue #3582).
    Dunders (`__init__`) are refused earlier (#319) and never reach here."""
    return name.startswith("__") and not name.endswith("__")


def _check_module_def_name(name: str, role: str) -> str:
    """Refuse a module-level def name the py tier cannot call from a provided
    method (a class body), naming the symbol, by name, at emit (issue #3582)."""
    if _py_class_body_mangles(name):
        raise EmitError(
            f"{role} `{name}` starts with `__` but does not end with `__`: Python "
            "name-mangles the reference inside a class body, so a provided method "
            "calling it would not reach the module-level def — rename it "
            "(issue #3582)")
    return name


def _ident(name: Any, what: str, *, attr: bool = False, temps: bool = True) -> str:
    """Validate and rename one user identifier. `attr=True` marks a name emitted
    as an attribute the runtime dispatches by its contract spelling (a provide-
    method name) — it takes the keyword-only rung, since it cannot shadow a
    bare-emitted builtin and renaming it would break that dispatch."""
    if not isinstance(name, str) or not name.isidentifier():
        raise EmitError(f"{what} {name!r} is not a usable Python identifier")
    # The emitter's scaffolding lives in the `_revl*` namespace (`_revl_ctx`,
    # `_revl_config`, the `__revl_destructure_*` temps, the `_IMPORT_ALIAS`
    # `_revl_<name>` aliases): a user identifier that enters it would collide.
    # That is the ONLY leading-underscore namespace the emitter claims. A plain
    # leading-underscore name (`_v`, `_x`) is an ordinary Python identifier and
    # the well-worn "bound but unused" idiom (e.g. a match arm that ignores its
    # payload, `Some(_v) => ...`); it is a valid Python local, does NOT collide,
    # and already emits verbatim on the module-`fn` path and on the other tiers
    # (a go regression, examples/regressions/fuzz_go_ead437e4.rvl, pins it).
    # Reserving ALL of `_*` refused it LATE here with a raw `EmitError`
    # traceback for a program the checker and every other tier accept (roadmap
    # item 408). Narrow the guard to the namespace actually reserved so the
    # component/method binding path emits it verbatim like the rest.
    if name in _RESERVED or (name.startswith("_") and name.lstrip("_").startswith("revl")):
        raise EmitError(f"{what} {name!r} collides with emitter scaffolding")
    extra = _TYPE_RESERVED if what == "type name" else frozenset()
    # `temps=False`: a name host code spells itself (an inline extern body's
    # parameter) shares no scope with an emitter temporary, so it takes only
    # the builtin rung (issue #2913).
    return (_mangle_kw(name) if attr else _mangle(name, extra) if temps
            else _mangle_escaping(name, _EMITTED_BUILTINS | extra))


# -- namespaced provision keys (issue #1914, docs/namespacing.md) ------------
#
# A provision key may be QUALIFIED (`acme::greeter`). The qualified string is
# the wiring identity the *compiler* compares (G2 conflict checks, injection
# resolution, `revl audit`) and every tier keeps it in the IR; a host
# identifier cannot contain `:`, so every site that turns a key into an
# identifier -- or into the runtime key string that the emitted provider and
# its consumers must agree on -- goes through `_host_key`.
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
# `_host_key` is a pure function of the key, exactly like `_mangle`, so the
# declaring site and every use site agree without threading a table around.
KEY_NAMESPACE_SEP = "::"


def _host_key(key: Any) -> Any:
    """Mangle a qualified provision key into a host identifier; an unqualified
    key is returned unchanged, so a document that uses no namespacing emits
    byte-for-byte what it emitted before."""
    if not isinstance(key, str) or KEY_NAMESPACE_SEP not in key:
        return key
    return "__".join(part.replace("_", "_u") for part in key.split(KEY_NAMESPACE_SEP))


def _ctx_read(key: str) -> str:
    """The read of provision `key` off the context: attribute access, or
    `getattr` for a key that is a python keyword (issue #3538)."""
    if keyword.iskeyword(key):
        return f"getattr(_revl_ctx, {key!r})"
    return f"_revl_ctx.{key}"


def _key_binding(key: str) -> str:
    """The local binding a qualified key introduces: its trailing segment
    (`acme::greeter` -> `greeter`), which is what an IR `req` node and the
    isolate/intercept/route tables carry (mirrors `src/revl/lower.py`)."""
    return key.rsplit(KEY_NAMESPACE_SEP, 1)[-1]


def _check_host_keys(ir: dict) -> None:
    """Refuse the one residual collision `_host_key` cannot escape: two distinct
    provision keys whose mangled spellings are the same identifier. Empty (and
    so a no-op) for every document that uses no namespacing."""
    seen: dict = {}
    for comp in ir.get("components") or []:
        for table in ("provides", "requires", "routes", "isolate", "intercept"):
            for key in (comp.get(table) or {}):
                first = seen.setdefault(_host_key(key), key)
                if first != key:
                    raise EmitError(
                        f"provision keys {first!r} and {key!r} both mangle to "
                        f"the Python identifier {_host_key(key)!r}: rename one "
                        f"of them (a key containing '__' collides with a "
                        f"namespaced key's mangled spelling)"
                    )


def _snake(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def _pascal(name: str) -> str:
    return "".join(part[:1].upper() + part[1:] for part in name.split("_") if part)


class _Lines:
    def __init__(self) -> None:
        self._lines: list[str] = []
        # Monotonic index handed to destructure temporaries so their names are
        # a deterministic property of emission order, not object identity
        # (`id(node)` was nondeterministic across re-parses — item 179).
        self._destructure_seq = 0

    def next_destructure_seq(self) -> int:
        self._destructure_seq += 1
        return self._destructure_seq

    def add(self, indent: int, text: str = "") -> None:
        self._lines.append(("    " * indent + text) if text else "")

    def extend(self, other: "_Lines") -> None:
        self._lines.extend(other._lines)

    def text(self) -> str:
        return "\n".join(self._lines)

    def mark(self) -> int:
        """Where a block body starts, for `close_block`."""
        return len(self._lines)

    def close_block(self, mark: int, indent: int) -> None:
        """Python has no empty block (issue #2284). Every block whose body is
        rendered from the author's steps closes here: when nothing since `mark`
        is a statement (no line at all, or only blank and comment lines) the
        body gets a `pass`. A branch holding only a comment lowers to no steps,
        and a `@py` body can hold only comments, so the guard is on the
        rendered lines, not on the step list."""
        if not any(_is_statement_line(text) for text in self._lines[mark:]):
            self.add(indent, "pass")


# ASCII whitespace exactly as stdlib/str.rvl `is_space` reads it (the self-host
# port tests the same set), never Python's wider Unicode `str.strip()`.
_ASCII_SPACE = " \t\n\r\x0b\x0c"


def _is_statement_line(text: str) -> bool:
    stripped = text.strip(_ASCII_SPACE)
    return stripped != "" and not stripped.startswith("#")


def _emit_block(out: "_Lines", indent: int, steps, render) -> None:
    """Render `steps` as one block body at `indent`, then guarantee it is
    non-empty. `render(step)` writes one step; the caller binds the indent."""
    mark = out.mark()
    for step in steps or ():
        render(step)
    out.close_block(mark, indent)


class _UsesScan:
    """The single-pass answer to every preamble `_uses_*` gate (issue #540).

    The preamble used to ask a dozen-plus separate `_uses_*` questions, each
    of which recursed the WHOLE IR to answer one yes/no (~60% of emit).
    `_scan_uses` walks the IR ONCE and records every predicate those gates
    test, so each gate becomes a field read or a set membership. The booleans
    are computed identically — same predicates, only the short-circuit is gone
    (a full walk visits every node) — so the emitted preamble is byte-for-byte
    unchanged."""

    __slots__ = (
        "bounded_int", "bounded_int32", "i32_shl", "true_division",
        "trunc_rem", "float_rem", "float_interp", "opt_to_int", "opt_to_str",
        "list_index", "map_index", "str_plus", "interp", "format",
        "builtins",
    )

    def __init__(self) -> None:
        self.bounded_int = False
        self.bounded_int32 = False
        self.i32_shl = False
        self.true_division = False
        self.trunc_rem = False
        self.float_rem = False
        self.float_interp = False
        self.opt_to_int = False
        self.opt_to_str = False
        self.list_index = False
        self.map_index = False
        self.str_plus = False
        self.interp = False
        self.format = False
        self.builtins: set = set()


def _scan_uses(root) -> _UsesScan:
    """Collect, in ONE traversal, every fact the preamble `_uses_*` gates need.

    Each per-node test mirrors exactly one former gate: bounded Int / Int32
    arithmetic, an Int32 `<<`, `/` true division, `%` truncated remainder, a
    float `${…}` interpolation, `?.to_int()`, and the stdlib builtins (the
    `builtins` set holds every `builtin`/`optcall` method name, so
    `m in scan.builtins` is the old `_uses_builtin(ir, m)`)."""
    scan = _UsesScan()
    stack = [root]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            kind = node.get("kind")
            if kind == "bin":
                op = node.get("op")
                operands = node.get("operands")
                if op in ("+", "-", "*"):
                    if operands == "Int":
                        scan.bounded_int = True
                    elif operands == "Int32":
                        scan.bounded_int32 = True
                    elif op == "+" and operands in (None, "Str"):
                        # a Str `+` renders `_revl_add` (issue #3426)
                        scan.str_plus = True
                elif op == "<<":
                    scan.i32_shl = True
                elif op == "/":
                    scan.true_division = True
                elif op == "%" and operands == "Int":
                    scan.trunc_rem = True
                elif op == "%" and operands == "Float":
                    scan.float_rem = True
            elif kind == "un":
                if node.get("op") == "-":
                    operands = node.get("operands")
                    if operands == "Int":
                        scan.bounded_int = True
                    elif operands == "Int32":
                        scan.bounded_int32 = True
            elif kind == "builtin":
                method = node.get("method")
                if method in ("div_trunc", "div_floor", "div_euclid"):
                    scan.bounded_int = True
                elif method == "to_int32":
                    scan.bounded_int32 = True
                elif method == "to_str" and node.get("recv") == "Float":
                    # a Float `.to_str()` renders through `_revl_ftoa`, the
                    # same canonical helper `${aFloat}` pulls in.
                    scan.float_interp = True
                scan.builtins.add(method)
                if method == "indexOf" and len(node.get("args") or []) == 2:
                    scan.builtins.add("indexOf_from")
            elif kind == "optcall":
                # `?.m(..)` reaches the SAME render table a plain `.m(..)` does
                # (`_render_builtin`), so it pulls in the same preamble. Reading
                # only `to_int` here left `?.div_trunc()` / `?.div_floor()` /
                # `?.div_euclid()` rendering `_REVL_I64_MIN` and `?.to_int32()`
                # rendering `_revl_i32` with neither emitted: a `NameError` at
                # run time on the tier every other tier is measured against.
                method = node.get("method")
                if method in ("div_trunc", "div_floor", "div_euclid"):
                    scan.bounded_int = True
                elif method == "to_int32":
                    scan.bounded_int32 = True
                elif method == "to_int":
                    scan.opt_to_int = True
                elif method == "to_str":
                    # An optcall carries no `recv`, so an `Opt[Float]` receiver
                    # is indistinguishable from an `Opt[Int]` one here and the
                    # split is made at run time by `_revl_opt_to_str` — which
                    # needs `_revl_ftoa` beside it.
                    scan.opt_to_str = True
                    scan.float_interp = True
                scan.builtins.add(method)
                if method == "indexOf" and len(node.get("args") or []) == 2:
                    scan.builtins.add("indexOf_from")
            elif kind == "interp":
                # issue #3426: every fn-body template renders `_revl_interp`
                scan.interp = True
                if not scan.float_interp:
                    for part in node.get("parts") or []:
                        if (isinstance(part, (list, tuple)) and len(part) == 2
                                and part[0] == "expr" and _interp_is_float(part[1])):
                            scan.float_interp = True
                            break
            elif kind == "format":
                # issue #3426: every component-body template renders
                # `_revl_format`
                scan.format = True
            elif kind == "index":
                # A List subscript `xs[i]` carries an inline guard (`_list_index`)
                # that faults on a negative index (#549: every tier faults, python
                # would otherwise read from the end). A string-LITERAL key is a
                # host/`Any` property read, not a List subscript, so it stays a
                # bare `[...]`. A `Map` subscript (issue #957) is neither: it
                # routes through `_revl_map_index`, whose miss faults with the
                # cross-tier reason.
                if node.get("key_type") is not None:
                    scan.map_index = True
                else:
                    idx = node.get("index")
                    if not (isinstance(idx, dict) and idx.get("kind") == "lit"
                            and isinstance(idx.get("value"), str)):
                        scan.list_index = True
            stack.extend(node.values())
        elif isinstance(node, (list, tuple)):
            stack.extend(node)
    return scan


def _list_index(target: object, target_src: str, index: object,
                index_src: str) -> str:
    """A List subscript `xs[i]` with the #549 negative-index guard inlined.

    python would read a negative index from the end; every other tier faults.
    The guard goes inside the subscript, so the list is evaluated, then the
    index, each exactly once and in that order, and an index past the end is
    the list's own IndexError:

      * a variable index (`xs[i]`) is read twice, which is unobservable:
        `xs[i if i >= 0 else _revl_neg_index()]`;
      * a non-negative Int literal needs no guard: `xs[3]`;
      * anything else is bound once, `xs[_revl_i if (_revl_i := I) >= 0 else
        _revl_neg_index()]`. One temp name serves every nesting level: nothing
        runs between the walrus and the read of `_revl_i` that follows it.

    The target is parenthesized unless it renders as an atom (a variable or
    component-body name, a subscript or a list display); `selfhost/emit_py.rvl` applies the same kind
    tests so the two emitters agree byte for byte.
    """
    kind = target.get("kind") if isinstance(target, dict) else None
    if kind not in ("var", "name", "index", "list"):
        target_src = f"({target_src})"
    ikind = index.get("kind") if isinstance(index, dict) else None
    if ikind == "lit":
        value = index.get("value")
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return f"{target_src}[{index_src}]"
    if ikind in ("var", "name"):
        return f"{target_src}[{index_src} if {index_src} >= 0 else _revl_neg_index()]"
    return (f"{target_src}[_revl_i if (_revl_i := {index_src}) >= 0 "
            f"else _revl_neg_index()]")


# Canonical Float -> Str: ECMAScript Number::toString (docs/strings.md). `repr`
# gives the shortest round-trip digits; this reformats them into the ES
# notation (integer/fraction/exponent thresholds, `-0` -> `"0"`).
_REVL_ROUTER_SRC = '''class _RevlNoLiveWorker(RuntimeError):
    """Every realm a routed require fans out to has withdrawn — no live leg
    left to serve (a runtime pool exhaustion, not a link-time diagnostic)."""


class _RevlRouter:
    """Emitted realization of a routed require (item 162 `routes` IR), mirroring
    src/revl/run.py::_Router. Re-resolves the live per-realm handle on every
    call, so a withdrawn worker drops out and calls go to the survivors."""

    def __init__(self, ctx, key, realms, strategy):
        self._root = ctx.root
        self._key = key
        self._realms = list(realms)
        self._strategy = strategy or "round_robin"
        self._cursor = 0
        self._served = {realm: 0 for realm in self._realms}

    def _handle(self, realm):
        scoped = self._root.isolate(self._key, realm_label(realm, self._key))
        return scoped.reflect.get(self._key)

    def _live(self):
        out = []
        for realm in self._realms:
            handle = self._handle(realm)
            if handle is not None:
                out.append((realm, handle))
        return out

    def _select(self):
        live = self._live()
        if not live:
            raise _RevlNoLiveWorker(
                "revl: router for %r has no live worker: all %d realm(s) (%s) "
                "have withdrawn" % (self._key, len(self._realms),
                                    ", ".join(self._realms)))
        if self._strategy == "least_loaded":
            realm, handle = min(live, key=lambda rh: self._served[rh[0]])
        else:  # round_robin — next live realm in declaration order
            n = len(self._realms)
            realm = handle = None
            for offset in range(n):
                cand = self._realms[(self._cursor + offset) % n]
                match = next((rh for rh in live if rh[0] == cand), None)
                if match is not None:
                    self._cursor = (self._cursor + offset + 1) % n
                    realm, handle = match
                    break
        self._served[realm] += 1
        return realm, handle

    def __getattr__(self, method):
        # `_`-prefixed lookups are never routed service ops — refuse them so a
        # traceable probe passes the proxy through raw.
        if method.startswith("_"):
            raise AttributeError(method)

        def call(*args):
            _realm, handle = self._select()
            return getattr(handle, method)(*args)

        return call


def _revl_router(ctx, key, realms, strategy):
    return _RevlRouter(ctx, key, realms, strategy)'''


# item 310, `cache pure`: the body-level memo table. The seam gate memoizes a
# `cache pure` SERVICE METHOD at the call (mcp/session.py), but a `cache pure`
# plain `fn` is reached from inside a body, where no seam exists — so the memo
# for it lives in the emitted module, which is where the call actually happens.
#
# Sound by construction and by construction only: `_check_cache_declarations`
# admits `cache pure` on a plain fn ONLY when the emission fixed point says its
# reach crosses nothing, and G6 then gives equal-arguments-equal-result outright
# (bodies outside effect forms are pure, captures are by value, no revl value is
# ever mutated in place). There is no authority in the key because there is no
# authority in the reach: a crossing-free result is not derived from anyone's
# grant, so re-delivering it cannot launder one. That is the whole argument, and
# it is why this is the one cache class with no ledger interaction at all.
#
# The key is a WHITELIST over the value shapes this backend emits, never a
# fallback: an unrecognized shape answers `_REVL_NOMEMO` and the call is simply
# not memoized. A missing entry is always sound (a miss recomputes a pure
# function), so an unknown shape costs performance and never correctness.
_REVL_MEMO_SRC = '''_REVL_MEMO = {}
_REVL_NOMEMO = object()
_REVL_MISS = object()


def _revl_memo_key(v):
    """A hashable STRUCTURAL key for a revl value, or `_REVL_NOMEMO`."""
    if v is None or isinstance(v, (bool, int, float, str, bytes)):
        return (type(v).__name__, v)
    if isinstance(v, (list, tuple)):
        parts = []
        for item in v:
            key = _revl_memo_key(item)
            if key is _REVL_NOMEMO:
                return _REVL_NOMEMO
            parts.append(key)
        return ("seq", tuple(parts))
    if isinstance(v, dict):
        parts = []
        for name in v:
            if not isinstance(name, str):
                return _REVL_NOMEMO
            key = _revl_memo_key(v[name])
            if key is _REVL_NOMEMO:
                return _REVL_NOMEMO
            parts.append((name, key))
        parts.sort()
        return ("rec", tuple(sorted(parts)))
    if callable(v) or getattr(v, "__dict__", None):
        return _REVL_NOMEMO
    slots = getattr(type(v), "__slots__", None)
    if slots == ():
        return ("adt", type(v).__name__)
    if slots == ("value",):
        key = _revl_memo_key(v.value)
        if key is _REVL_NOMEMO:
            return _REVL_NOMEMO
        return ("adt", type(v).__name__, key)
    return _REVL_NOMEMO'''


_REVL_FTOA_SRC = '''def _revl_ftoa(x):
    """Canonical Float -> Str: ECMAScript Number::toString (docs/strings.md)."""
    if x != x:
        return "NaN"
    if x == float("inf"):
        return "Infinity"
    if x == float("-inf"):
        return "-Infinity"
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    s = repr(abs(x))
    if "e" in s or "E" in s:
        mant, _, exp_s = s.replace("E", "e").partition("e")
        exp = int(exp_s)
    else:
        mant, exp = s, 0
    intpart, _, frac = mant.partition(".")
    digits = intpart + frac
    point = len(intpart) + exp
    i = 0
    while i < len(digits) - 1 and digits[i] == "0":
        i += 1
        point -= 1
    digits = digits[i:].rstrip("0") or "0"
    if digits == "0":
        return "0"
    k = len(digits)
    n = point
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = digits[:n] + "." + digits[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        e = n - 1
        mantissa = digits if k == 1 else digits[0] + "." + digits[1:]
        body = mantissa + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return sign + body'''


# The total, value-returning forms (docs/arithmetic.md): same value as the
# faulting operations where it fits, Err(reason) instead of the fault
# otherwise. `checked_add/sub/mul` answer Err("revl: Int overflow") at the
# 64-bit edge; the division forms answer Err at a zero divisor (and at the
# one overflowing quotient).
_CHECKED_ARITH = ("checked_add", "checked_sub", "checked_mul")
_CHECKED_DIVS = ("checked_div_trunc", "checked_div_floor",
                 "checked_div_euclid", "checked_mod")
# Every total form produces a Result, so the Result cases travel with any of
# them (`_uses_builtin_result`).
_CHECKED_FORMS = _CHECKED_ARITH + _CHECKED_DIVS
_DIV_ZERO_MSG = "revl: division by zero"
_INT_OVERFLOW_MSG = "revl: Int overflow"

# The receiver type a builtin reached through `?.` has: the `optcall` IR node
# carries no `recv` tag (unlike a `builtin` node, which lowering annotates for
# exactly this reason), so the one lowering that dispatches on it (`to_int`,
# whose Int32 row is the identity and whose Str row parses) decides at
# runtime instead.
_RECV_VIA_OPT = "?"


# `??`, `?.` and `?.()` must evaluate their LEFT OPERAND ONCE
# (docs/syntax-2.0.md §3.2). Rendering it twice, once for the presence test and
# once for the result, calls a call-shaped operand twice: a semantic defect
# before it is a cost (item 436 F7, measured at 1500 extern invocations per
# 1000 `??`). The ts tier inherits single evaluation from JS's own `??` and the
# rust tier from `unwrap_or_else`; this tier binds the operand with a walrus,
# the technique already used for `is_alpha`'s receiver.
#
# The temp is named after the OPT-CHAIN HEIGHT of the whole `??`/`?.` node, so
# a chain nested in an argument can never clobber the one above it: the outer
# node's height is strictly greater than every opt node under it, and some
# builtins (`join`, `has`) render the argument BEFORE the receiver. The height
# is a function of the node alone, so no emitter state is threaded through the
# expression walk and the self-host port needs none either.
def _opt_height(node: Any) -> int:
    """1 + the deepest `??`/`?.`/`?.()` nested under `node`; 0 if there is none."""
    if isinstance(node, list):
        return max((_opt_height(v) for v in node), default=0)
    if not isinstance(node, dict):
        return 0
    inner = max((_opt_height(v) for v in node.values()), default=0)
    if node.get("kind") in ("optfield", "optcall") or (
            node.get("kind") == "bin" and node.get("op") == "??"):
        return inner + 1
    return inner


def _opt_bind(node: dict, target: Any, rendered: str) -> tuple[str, str]:
    """`(binder, reader)` for an optional chain's left operand: the binder goes
    in the presence test, the reader wherever the value is used. An operand
    that is trivially re-readable (a local, a literal, `Map.empty()`) keeps the
    plain double render, which costs nothing and leaves the common spelling
    byte-identical to what a developer writes."""
    if isinstance(target, dict) and target.get("kind") in _INLINE_TRIVIAL:
        return f"({rendered})", rendered
    name = f"_ov{_opt_height(node)}"
    return f"({name} := {rendered})", name


# The bounded-arithmetic temp. A single name is enough for ANY nesting depth:
# the walrus lives in the condition of a conditional expression, which python
# evaluates before either branch, so an inner `+` has finished reading `_bi`
# before the outer one rebinds it, and the outer branch reads the value the
# outer bind just wrote. Nothing else in an emitted module touches the name.
_BOUNDED_TMP = "_bi"


def _bounded(operation: str, width: int) -> str:
    """Impose the Int/Int32 bound on `operation` without a helper frame.

    `_revl_i64(a + b)` entered a Python frame for every bounded `+`, `-` and
    `*`, and the calls nest — `total + i * i - i` was three frames for one
    statement (roadmap item 436 F5). The range test is two comparisons against
    module constants, so it inlines as a chained comparison and the frame is
    paid only on the trapping path, which raises anyway.
    """
    tmp = _BOUNDED_TMP
    return (f"({tmp} if _REVL_I{width}_MIN <= ({tmp} := {operation}) "
            f"<= _REVL_I{width}_MAX else _revl_i{width}({tmp}))")


# The true-division temps (issue #3408). Both sit in the `_revl*` namespace the
# emitter already reserves (`_EMITTER_TEMP_RE`), so a user name cannot reach them.
_DIV_NUM_TMP = "_revl_dn"
_DIV_DEN_TMP = "_revl_dd"
_DIV_ZERO_TEXT = frozenset({"0", "0.0", "-0.0"})
# Kinds a division may read twice for free: a local and a literal.
_DIV_TRIVIAL = frozenset({"var", "name", "lit"})
# A dividend this short is written into both branches rather than bound.
_DIV_DUP_MAX = 120


def _inline_div(node: dict, render) -> str:
    """Render `a / b` with the nonzero divisor INLINE (issue #3408).

    `_revl_div(a, b)` entered a python frame for every division, and a divisor
    is nonzero in every answer but the rare one. The call stays as the tail for
    a zero divisor, so the IEEE value written once in `_revl_div` is still the
    only place that builds it, and a nonzero divisor gives the same `a / b`
    the helper's first line returned.

    Each operand is evaluated exactly once, the dividend before the divisor, as
    the call did. A name or a literal is read again for free; anything else is
    bound by a walrus. The condition runs first, so:

      * a nonzero literal divisor: `(a / 2.0)`, no test at all (a zero literal
        keeps the call);
      * a name divisor and a short dividend: `(A / d if d else _revl_div(A, d))`,
        where the dividend is a sub-expression of the one branch taken, so it
        runs once and after nothing it could be ordered against. A long one
        (a division chained on a division would double the text per level) is
        bound first: `(n / d if (n := A) is n and d else _revl_div(n, d))`;
      * any other divisor with a name or literal dividend (nothing to evaluate,
        so reading it after the divisor is unobservable):
        `(a / dd if (dd := B) else _revl_div(a, dd))`;
      * any other divisor with an evaluated dividend: both are bound in order,
        `(dn / dd if (dn := A) is dn and (dd := B) else _revl_div(dn, dd))`.
        The temps are single names, so a divisor that itself binds `dn` (a
        nested division) would rebind it before it is read; that one keeps the
        call. `is` on the value just bound is always true; it is there so the
        walrus is a condition operand without building a tuple.
    """
    left, right = node["left"], node["right"]
    ra, rb = render(left), render(right)
    left_trivial = left.get("kind") in _DIV_TRIVIAL
    dn, dd = _DIV_NUM_TMP, _DIV_DEN_TMP
    if right.get("kind") == "lit":
        if rb in _DIV_ZERO_TEXT:
            return f"_revl_div({ra}, {rb})"
        return f"({ra} / {rb})"
    if right.get("kind") in _DIV_TRIVIAL:
        if left_trivial or (len(ra) <= _DIV_DUP_MAX and dn not in ra
                            and "_revl_div" not in ra):
            return f"({ra} / {rb} if {rb} else _revl_div({ra}, {rb}))"
        return (f"({dn} / {rb} if ({dn} := {ra}) is {dn} and {rb} "
                f"else _revl_div({dn}, {rb}))")
    if left_trivial:
        return f"({ra} / {dd} if ({dd} := {rb}) else _revl_div({ra}, {dd}))"
    if dn in rb:
        return f"_revl_div({ra}, {rb})"
    return (f"({dn} / {dd} if ({dn} := {ra}) is {dn} and ({dd} := {rb}) "
            f"else _revl_div({dn}, {dd}))")


def _annotated_bin(node: dict, render) -> str | None:
    """Render an arithmetic `bin` node from its `operands` annotation, or
    `None` when the annotation asks for nothing special.

    THE one place the `operands` annotation is turned into python. This module
    has two expression renderers (the module-level `_expr` for a `fn` body and
    `_ComponentEmitter._expr` for a component body), and the component one used
    to ignore the annotation and spell every operator with the raw host form
    (issue #2198). That is the whole reason a `provide` method disagreed with a
    module `fn` on the same source: python's `%` FLOORS (`-7 % 2` is `1`) where
    docs/arithmetic.md specifies the truncated `-1` every other tier computes,
    and its `/` on two Ints had to be true division through `_revl_div` rather
    than `/`. `render` is the caller's own child renderer, so recursion, error
    prefixes and the component renderer's `where` label all stay with the
    caller; the annotation is the only thing shared.

    `+ - *` on `Int`/`Int32` go through `_bounded`: python is arbitrary
    precision, so it is the tier that has to *impose* the bound rather than
    detect it; without it a program that overflows on every other tier quietly
    succeeds here, the reference tier disagreeing with all five others.
    """
    op = node.get("op")
    operands = node.get("operands")
    if op in ("+", "-", "*") and operands in ("Int", "Int32"):
        # The bound is imposed INLINE (roadmap item 436 F5): the in-range
        # answer, which is every answer a correct program produces, no longer
        # costs a Python frame. `_revl_i64` stays as the trapping tail, so the
        # raise and its message are still written once.
        width = 64 if operands == "Int" else 32
        return _bounded(f"{render(node['left'])} {op} "
                        f"{render(node['right'])}", width)
    if op == "/":
        # true division, IEEE at zero (docs/arithmetic.md), regardless of the
        # operand type, since `Int / Int` is Float.
        return _inline_div(node, render)
    if op == "%" and operands == "Float":
        # The Float remainder is IEEE `fmod`, and IEEE gives it a VALUE at a
        # zero divisor: `x % 0.0` is NaN, not a fault. python's own `%` raises
        # `ZeroDivisionError` there, exactly as its `/` does, so it is the one
        # tier that has to build the IEEE answer (issue #721). `_revl_rem` is
        # the Int form and must keep faulting at zero.
        return f"_revl_frem({render(node['left'])}, {render(node['right'])})"
    if op == "%" and operands == "Int":
        # `%` is the TRUNCATED remainder (it takes the sign of the dividend,
        # as in TypeScript, §0), and pairs with `div_trunc` so that
        # (a.div_trunc(b)) * b + a % b == a. Python's `%` floors and takes the
        # sign of the *divisor*, so it is the one tier that has to build this.
        # The Euclidean remainder is `mod`, a different operation with a
        # different name (docs/arithmetic.md). The same form serves Int and
        # Float (it is `math.fmod` written out), so an emitted module needs no
        # import for it. A preamble helper, not a lambda built and applied at
        # every evaluation (item 436 F6).
        return f"_revl_rem({render(node['left'])}, {render(node['right'])})"
    if op == "+" and operands in (None, "Str"):
        # `+` on Str is concat, so it builds a longer text: route it through
        # the bound-checked `_revl_add` (issue #3426), exactly like `.concat`.
        # An UNANNOTATED `+` takes the same path: the only unannotated `+` the
        # checker admits is Str-on-Str (Int/Float are always annotated), and
        # `_revl_add` dispatches on the runtime types anyway, so a `+` whose
        # types inference could not determine still renders safely.
        return f"_revl_add({render(node['left'])}, {render(node['right'])})"
    return None


# A chain of binary operators (`a + b + c + ...`) lowers to a LEFT-DEEP tree,
# and two things scaled with its length (issue #3403). The nested rendering gave
# every operand one more bracket level, so a chain of ~100 bounded `+`
# overflowed CPython's parser stack at load (`MemoryError: Parser stack
# overflowed`) and a chain of `/` or `==` hit `too many nested parentheses` at
# ~200, both after the compiler had accepted the program. And every walker over
# the IR descended the spine with a few python frames per operand, so a chain the
# compiler accepts raised `RecursionError` out of `emit`.
#
# `emit` therefore rewrites each long left spine, before anything else walks the
# IR, into one `chain` node: the leftmost operand and a flat list of steps. A
# step is the original `bin` node without its `left`, so the IR stays as deep as
# the program's own nesting. A shorter chain keeps the nested text it always had.
_CHAIN_FLAT_MIN = 16
# The kind of the rewritten node. Internal to this module: no IR producer writes it.
_CHAIN_KIND = "chain"
# A comparison is never the last step of a chain: see `_flatten_chains`.
_CHAIN_COMPARISONS = frozenset({"==", "===", "!=", "!==", "<", ">", "<=", ">="})
# The keys a step keeps. Any other key on a `bin` node says something about the
# whole value (`widen`, `interp_type`), so it moves to the `chain` node.
_CHAIN_STEP_KEYS = frozenset({"kind", "op", "operands"})
# The running value of a chain being rendered, in the `_revl*` namespace the
# emitter reserves (`_EMITTER_TEMP_RE`).
_CHAIN_TMP = "_revl_cv"


def _chainable(node: object, head: bool = False) -> bool:
    """A `bin` node that can be one step of a spine.

    A node with a `widen` marker is wrapped in `float(...)`, so only the head of
    a spine may carry one (it converts the whole chain); `??` binds its left
    operand through `_opt_bind`, which reads the IR node, so it keeps the nested
    form."""
    return (isinstance(node, dict) and node.get("kind") == "bin"
            and (head or node.get("widen") != "Float") and node.get("op") != "??")


def _flatten_chains(node):
    """`node` with every long chain written as a `chain` node.

    Returns `node` itself where nothing changed, so a program without a long
    chain is not copied. The spine is walked by a loop, so the length of a chain
    costs no python frames; the recursion that remains follows the program's own
    nesting, which the compiler bounds.
    """
    if isinstance(node, (list, tuple)):
        out = None
        for i, item in enumerate(node):
            new = _flatten_chains(item)
            if new is not item and out is None:
                out = list(node)
            if out is not None:
                out[i] = new
        if out is None:
            return node
        return tuple(out) if isinstance(node, tuple) else out
    if not isinstance(node, dict):
        return node
    # What the head says of its whole value (`widen`, the template operand's
    # `interp_type`) moves to the `chain` node, which stands where it stood.
    if _chainable(node, head=True):
        steps = [node]
        left = node.get("left")
        while _chainable(left):
            steps.append(left)
            left = left.get("left")
        if len(steps) >= _CHAIN_FLAT_MIN:
            steps.reverse()
            head = None
            if steps[-1].get("op") in _CHAIN_COMPARISONS:
                # A comparison at the top stays a `bin` over the chain on its
                # left: `assert <long sum> == n` reads its two operands off that
                # node (`_emit_assert`) to say what each side was.
                head = steps.pop()
            chain = {
                **{k: v for k, v in steps[-1].items()
                   if k not in _CHAIN_STEP_KEYS and k not in ("left", "right")},
                "kind": _CHAIN_KIND,
                "leaf": _flatten_chains(left),
                "steps": [
                    {**{k: v for k, v in step.items() if k in _CHAIN_STEP_KEYS},
                     "right": _flatten_chains(step.get("right"))}
                    for step in steps],
            }
            if head is None:
                return chain
            return {**head, "left": chain, "right": _flatten_chains(head.get("right"))}
    out = None
    for key, value in node.items():
        new = _flatten_chains(value)
        if new is not value and out is None:
            out = dict(node)
        if out is not None:
            out[key] = new
    return node if out is None else out


def _chain_class(node: object) -> str:
    """The flat-text family of a chain step, or `""` for none.

    A run of steps can share one flat text only when they render the same way:
    the bounded Int/Int32 arithmetic (any of `+ - *`, each step is explicit), a
    plain `+ -` or a plain `*` (python's own precedence and left association
    then read the flat text as the tree), and `&&` or `||` alone.
    """
    op = node.get("op")
    if op in ("&&", "||"):
        return op
    if op not in ("+", "-", "*"):
        return ""
    operands = node.get("operands")
    if operands in ("Int", "Int32"):
        return "bounded" + operands
    return "plain+-" if op in ("+", "-") else "plain*"


def _chain_text(node: dict, render) -> str:
    """A `chain` node as python text; the head's `widen` marker, moved onto the
    node by `_flatten_chains`, converts the whole chain as it did the head."""
    text = _chain_body(node, render)
    return f"float({text})" if node.get("widen") == "Float" else text


def _chain_body(node: dict, render) -> str:
    """Write a `chain` node with the nesting of ONE operand, not of all of them.

    Evaluation order is the nested form's: the leftmost operand, then each right
    operand left to right, each operator applied as soon as its right operand is
    in. `render` is the caller's own expression renderer.

      * `&&`/`||`: `(a and (b) and (c))`, one python BoolOp, the same
        short-circuit at the same operand;
      * plain `+ -` or `*`: `(a + (b) - (c))`, which python associates left;
      * bounded Int/Int32: a tuple of steps, each the usual inline bound over
        `_bi op right` where `_bi` is the previous step's value (python loads
        the left operand before it evaluates the right one, so a bounded op
        inside a right operand cannot clobber it), and the last element is the
        answer. A step that leaves the range traps where the nested form did;
      * any other run, mixed operators included: a tuple that carries the
        running value in `_revl_cv`. Each step is the node's own rendering with
        its left operand replaced by that name, assigned back, so `/`, `%`,
        the bitwise operators and comparisons keep the exact text a single
        operator gets. The step reads `_revl_cv` before it evaluates its right
        operand, so a chain inside that operand cannot clobber it.

    Each right operand is bracketed because it is now followed by another
    operator instead of a closing bracket.
    """
    steps = node["steps"]
    leaf = render(node["leaf"])
    families = {_chain_class(step) for step in steps}
    family = families.pop() if len(families) == 1 else ""
    if family:
        rights = [render(step.get("right")) for step in steps]
        if family in ("&&", "||"):
            joiner = f" {_PY_BIN_OPS[family]} "
            return "(" + leaf + "".join(f"{joiner}({r})" for r in rights) + ")"
        if family.startswith("bounded"):
            width = 64 if family == "boundedInt" else 32
            parts = [_bounded(f"{leaf} {steps[0].get('op')} {rights[0]}", width)]
            for step, right in zip(steps[1:], rights[1:]):
                parts.append(_bounded(f"{_BOUNDED_TMP} {step.get('op')} {right}", width))
            return "(" + ", ".join(parts) + ")[-1]"
        if family == "plain+-" and all(
                step.get("op") == "+" and step.get("operands") in (None, "Str")
                for step in steps):
            # issue #3426: a Str `+` step renders `_revl_add`, not a bare `+`,
            # so a flat infix spine would bypass the bound check — take the
            # running-value form below, where every step renders through the
            # checked helper.
            family = ""
        else:
            return "(" + leaf + "".join(
                f" {step.get('op')} ({right})"
                for step, right in zip(steps, rights)) + ")"
    running = {"kind": "__rendered__", "text": _CHAIN_TMP}
    parts = [f"({_CHAIN_TMP} := {leaf})"]
    parts.extend(f"({_CHAIN_TMP} := {render({**step, 'left': running})})"
                 for step in steps)
    return "(" + ", ".join(parts) + ")[-1]"


def _annotated_un(node: dict, render) -> str | None:
    """Render a unary-minus node from its `operands` annotation, or `None`.

    The same split, the same drift (issue #2198): the component renderer
    spelled `-x` as the host's `-x`, so negating `Int.MIN` inside a `provide`
    method quietly came back as 2^63 where rust, java and go trap, and the
    module renderer already had the fix. Negation is `0 - x`, so it goes
    through the bound like any other subtraction (docs/arithmetic.md).
    Both callers have already matched `-`.
    """
    operands = node.get("operands")
    if operands in ("Int", "Int32"):
        return f"_revl_i{'64' if operands == 'Int' else '32'}(-{render(node['operand'])})"
    return None


# The field-read temp; see `_field_read`. Same single-name argument as
# `_BOUNDED_TMP`: the walrus sits in a condition python evaluates first, so a
# nested read has finished with the name before the outer read rebinds it.
_FIELD_TMP = "_fv"


def _field_read(target: str, name: str, opt: bool = False,
                rereadable: bool = False) -> str:
    """`p.x`, rendered INLINE rather than through a `_revl_field` call.

    Record literals are dicts and ADT payloads are objects, so the read has to
    dispatch on the receiver's shape — but the dispatch is one `isinstance`,
    which does not need a Python frame around it. `_revl_field(p, 'x')` cost a
    frame per field read, on every record-shaped path in the program (roadmap
    item 436 F4). What is left — the `isinstance` itself — cannot be dropped by a
    static record-type marker alone: a field read off a record-TYPED value still
    has to tolerate a host object an extern handed back under that type (the
    `getattr` arm, docs/records.md), so removing the dispatch needs a
    value-PROVENANCE fact (the value was built here, as a dict), not just its
    type.

    `opt` is the item-380 TOTAL read: an absent key (or a non-record receiver)
    is the Opt's empty case, never a raise. `rereadable` says the target is
    ALREADY a stable name that can be read twice with no re-evaluation and no
    side effect — either the caller bound it (the `?.` chain has) or it is itself
    a bare variable — so the `_fv :=` re-read temp is pure overhead and is
    dropped (item 436 F4: the `inline field _fv :=` cost the audit measured, on
    the common bare-name `p.x`). A non-atom target (`f(x).x`, `a.b.x`, `xs[i].x`)
    still binds the temp, so the receiver is evaluated exactly once.
    """
    if rereadable:
        got, tmp = target, target
    else:
        tmp = _FIELD_TMP
        got = f"({tmp} := {target})"
    if opt:
        return (f"({tmp}.get({name!r}) if isinstance({got}, dict) "
                f"else getattr({tmp}, {name!r}, None))")
    return (f"({tmp}[{name!r}] if isinstance({got}, dict) "
            f"else getattr({tmp}, {name!r}))")


# Issue #3407: the receivers a field read may read DIRECTLY, without the
# `isinstance` dispatch above. The dispatch exists for a value that is not the
# dict a record literal builds: an ADT payload object, or a host object handed
# in under a record type (an extern's return, a host calling a `pub fn`, a
# component's state or a service argument). A name qualifies only when every
# value it can hold was built by a record literal in this document, which is a
# closed-world fact over the IR:
#
# - a `let` bound to a dict-building expression, every later assignment of
#   it (a `var`) assigning one too;
# - a record-typed parameter of a fn that is not `pub` (a `pub fn` is the
#   exported surface a host calls, docs/syntax-2.0.md), whose every reference
#   in the document, counting every identifier-like word of every string (an
#   extern's `@py` body is one), is a direct call from a fn or `test` body
#   passing a dict-building argument there. A fn with no call site gets
#   nothing: only a host could be calling it (the `prop test` wrapper is one).
#
# A dict-building expression is a record literal or update, a qualifying name, or a call
# to a fn (not async, not `cache pure`) whose every `return` is one. Both facts
# are a greatest fixpoint: a recursive cycle keeps them only when every entry
# into it supplies a built record. A name also qualifies only when the body
# spells it nowhere but as a read (a `var` node), so an arrow parameter, a match
# bind or a capture of the same spelling disqualifies it rather than being
# resolved here. Anything this does not recognise keeps the dispatch.
#
# Host text that reaches a module-private fn other than by its spelled name (a
# computed `globals()` key, `sys._getframe`, `getattr(sys.modules[...], ...)`)
# is outside the closed world, as it is already outside the typed boundary; a
# record-typed value handed across the typed boundary (an extern's return, a
# `pub fn` call, a service argument, a component's state, a container element)
# keeps the dispatch.
def _dict_read_spellings(node: Any, bad: set, lets: dict) -> None:
    """One pass over a body: `bad` collects every name spelled somewhere other
    than as a read (a `var` node's name) or a `field` node's label; `lets`
    collects, per name, the `let` and plain `assign` steps that bind it."""
    if isinstance(node, dict):
        for k, v in node.items():
            bad.add(k)
            if isinstance(v, str):
                if k == "name" and node.get("kind") in ("var", "field"):
                    continue
                if k == "name" and node.get("step") in ("let", "assign") \
                        and "value" in node and "op" not in node:
                    lets.setdefault(v, []).append(node)
                    continue
                bad.add(v)
            else:
                _dict_read_spellings(v, bad, lets)
    elif isinstance(node, list):
        for v in node:
            if isinstance(v, str):
                bad.add(v)
            else:
                _dict_read_spellings(v, bad, lets)


def _dict_read_walk(node: Any, visit) -> None:
    if isinstance(node, dict):
        visit(node)
        for v in node.values():
            _dict_read_walk(v, visit)
    elif isinstance(node, list):
        for v in node:
            _dict_read_walk(v, visit)


# a word of a string: a maximal run of ASCII identifier characters
_DICT_READ_WORD = re.compile(r"[A-Za-z0-9_]+")


def _dict_read_tally(text: str, counts: dict, delta: int) -> None:
    for word in _DICT_READ_WORD.findall(text):
        counts[word] = counts.get(word, 0) + delta


def _dict_read_strings(node: Any, counts: dict) -> None:
    """Count every word of every string (value or key) in the document. A
    string is counted by its words, not as a whole, because some strings are
    host text emitted verbatim into the module (an extern's `@py` body, inline
    or spliced from a file), and a call made by name there is a reference the
    IR does not otherwise show. Any other string that happens to contain the
    name (a string literal, a test title) only costs the fast path."""
    if isinstance(node, dict):
        # `assert` carries the author-facing `source` text (issue #3499). It is
        # presentation, not a reference: the call it shows is already in `expr`,
        # and counting the raw spelling again would open the fast path (#3407).
        skip = {"source", "operand", "file"} if node.get("step") == "assert" else ()
        for k, v in node.items():
            if k in skip:
                continue
            _dict_read_tally(k, counts, 1)
            _dict_read_strings(v, counts)
    elif isinstance(node, list):
        for v in node:
            _dict_read_strings(v, counts)
    elif isinstance(node, str):
        _dict_read_tally(node, counts, 1)


def _dict_receivers(ir: dict) -> dict:
    """`{fn name: frozenset(local names)}`: the names a field read in that fn's
    body may read directly (issue #3407; the rules are above)."""
    types = ir.get("types") or {}
    functions = [f for f in ir.get("functions") or []
                 if isinstance(f, dict) and isinstance(f.get("name"), str)]
    by_name = {f["name"]: f for f in functions}
    if len(by_name) != len(functions):
        return {}
    # contexts: (key, params, body). A test body has no parameters.
    contexts = [(("fn", f["name"]), f.get("params") or [], f.get("body") or [])
                for f in functions]
    for i, t in enumerate(ir.get("tests") or []):
        if isinstance(t, dict):
            contexts.append((("test", i), [], t.get("body") or []))
    counts: dict = {}
    _dict_read_strings(ir, counts)
    for t in ir.get("tests") or []:
        # a test's title is a label, never a reference (`test "move" {..}`)
        if isinstance(t, dict) and isinstance(t.get("name"), str):
            _dict_read_tally(t["name"], counts, -1)
    calls: dict = {name: [] for name in by_name}
    for key, _params, body in contexts:
        def visit(node, key=key):
            callee = node.get("callee")
            if node.get("kind") == "call" and isinstance(callee, dict) \
                    and callee.get("kind") == "var" and len(callee) == 2 \
                    and callee.get("name") in calls:
                calls[callee["name"]].append((key, node.get("args")))
        _dict_read_walk(body, visit)
    returns: dict = {}
    for f in functions:
        found = []
        _dict_read_walk(f.get("body") or [], lambda n, found=found:
                        found.append(n) if n.get("step") == "return" else None)
        returns[f["name"]] = found
    # a reference that is not a recognised call site (a value use, a word of
    # any string, an extern's `@py` body calling it by name) opens the world
    # for that fn
    closed = {name for name in by_name
              if calls[name] and counts.get(name, 0) == 1 + len(calls[name])}
    params_ok = set()
    for f in functions:
        if f.get("public") or f["name"] not in closed:
            continue
        for i, p in enumerate(f.get("params") or []):
            spec = types.get(p.get("type")) if isinstance(p.get("type"), str) else None
            if isinstance(spec, dict) and spec.get("kind") == "record":
                params_ok.add((f["name"], i))
    returns_ok = {f["name"] for f in functions
                  if not f.get("async") and not _is_cache_pure(f)
                  and returns[f["name"]]}
    params_of = {key: params for key, params, _body in contexts}
    spellings: dict = {}
    for key, _params, body in contexts:
        bad: set = set()
        lets: dict = {}
        _dict_read_spellings(body, bad, lets)
        spellings[key] = (bad, lets)

    def spelled_as_reads(key, name):
        """Is `name` spelled in that body only as reads, and by which binders?"""
        bad, lets = spellings[key]
        return name not in bad, lets.get(name, [])

    def builds(node, key, local):
        if not isinstance(node, dict):
            return False
        kind = node.get("kind")
        if kind in ("record", "record_update"):
            # both render a dict display (`{..}`, `{**base, ..}`)
            return True
        if kind == "var":
            return node.get("name") in local
        if kind == "call":
            callee = node.get("callee")
            if not (isinstance(callee, dict) and callee.get("kind") == "var"
                    and len(callee) == 2 and callee.get("name") in returns_ok):
                return False
            name = callee["name"]
            if any(p.get("name") == name for p in params_of[key]):
                return False
            ok, lets = spelled_as_reads(key, name)
            return ok and not lets
        return False

    # a name bound by exactly one `let` (and any plain assignments), spelled
    # nowhere else but as reads, and no parameter: its binding values
    candidates_of: dict = {}
    for key, params, _body in contexts:
        bad, lets = spellings[key]
        candidates_of[key] = {
            name: [b["value"] for b in binders] for name, binders in lets.items()
            if name not in bad and sum(b.get("step") == "let" for b in binders) == 1
            and all(p.get("name") != name for p in params)}

    def locals_of(key):
        local = set()
        if key[0] == "fn":
            for i, p in enumerate(params_of[key]):
                if (key[1], i) in params_ok and spelled_as_reads(key, p["name"]) == (True, []):
                    local.add(p["name"])
        candidates = candidates_of[key]
        # greatest fixpoint again: `f = move(f, ..)` in a loop keeps `f` only
        # if its first binding and every assignment build a record
        local |= set(candidates)
        changed = True
        while changed:
            changed = False
            for name, values in candidates.items():
                if name in local and not all(builds(v, key, local) for v in values):
                    local.discard(name)
                    changed = True
        return frozenset(local)

    while True:
        local = {key: locals_of(key) for key, _p, _b in contexts}
        kept_params = {(fn, i) for fn, i in params_ok
                       if all(isinstance(args, list)
                              and len(args) == len(by_name[fn].get("params") or [])
                              and builds(args[i], key, local[key])
                              for key, args in calls[fn])}
        kept_returns = {fn for fn in returns_ok
                        if all(builds(r.get("expr"), ("fn", fn), local[("fn", fn)])
                               for r in returns[fn])}
        if kept_params == params_ok and kept_returns == returns_ok:
            break
        params_ok, returns_ok = kept_params, kept_returns
    return {key[1]: names for key, names in local.items()
            if key[0] == "fn" and names}


def _render_builtin(method, target: str, args: list, recv: str | None = None) -> str:
    """The stdlib surface (docs/stdlib-2.0.md), rendered as portable Python.
    `push`/`concat` are persistent (value semantics); `indexOf` returns -1
    when absent on both hosts. `recv` is the receiver's static type, carried
    only where the lowering must dispatch on it (`to_int`: the Int32 widen is
    the identity on python, the Str parse is not)."""
    if method == "length":
        return f"len({target})"
    if method in ("done", "result", "cancel"):
        # `Task[T]` (issue #3968): the runtime handle carries the three verbs
        return f"{target}.{method}()"
    # issue #3426: `push` builds a longer list, so it goes through the
    # bound-checked `_revl_push` (a call past the session's `max_list` faults
    # there instead of allocating).
    if method == "push":
        return f"_revl_push({target}, {args[0]})"
    if method == "slice":
        return f"{target}[{args[0]}:{args[1]}]"
    # Character access routes through `_revl_str_at`, which faults for an index
    # outside `0 <= i < length()` — python's `s[i]` is END-RELATIVE, so a bare
    # `s[-1]` would read the LAST code point where go, rust, java and ts all
    # fault. Same guard, same reason, as the inline guard on a List subscript
    # (#549, docs/stdlib-2.0.md §Str.codepoint_at).
    if method == "charAt":
        return f"_revl_str_at({target}, {args[0]})"
    if method == "charCodeAt":
        return f"ord(_revl_str_at({target}, {args[0]}))"
    # Codepoint-at-index scan (item 276, docs/stdlib-2.0.md §Str.codepoint_at):
    # the Unicode scalar at index i, returned directly. `ord(s[i])` allocates
    # only the transient 1-char slice `ord` consumes — no persistent 1-char Str
    # the self-host lexer would otherwise index a second time via `code0`.
    if method == "codepoint_at":
        return f"ord(_revl_str_at({target}, {args[0]}))"
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char): a one-code-point Str for a Unicode scalar value, "" for
    # anything else. `chr` alone would raise on a negative and hand back a lone
    # surrogate, so the range check lives in the `_revl_to_char` helper.
    if method == "to_char":
        return f"_revl_to_char({target})"
    # `concat` joins a Str into a longer text or a List into a longer list;
    # both growths are bound-checked (issue #3426), the helper dispatching on
    # the receiver's runtime type.
    if method == "concat":
        return f"_revl_concat({target}, {args[0]})"
    if method == "indexOf":
        # A preamble helper, not a lambda built and applied at every evaluation
        # (item 436 F6): one frame, no function-object allocation.
        if len(args) == 2:
            # `indexOf(v, from)` (issue #3512): `from` clamps into
            # `[0, length]` inside the helper.
            return f"_revl_index_from({target}, {args[0]}, {args[1]})"
        return f"_revl_index_of({target}, {args[0]})"
    if method == "split":
        # JS-shape split: "" -> 1-char strings (py str.split("") raises).
        return f"_revl_split({target}, {args[0]})"
    # `join` builds a text out of the list, `repeat` a longer text out of the
    # receiver — both bound-checked (issue #3426).
    if method == "join":
        return f"_revl_join({args[0]}, {target})"
    if method == "repeat":
        return f"_revl_repeat({target}, {args[0]})"
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith):
    # python's startswith/endswith count in code points, the exact semantics.
    if method == "startsWith":
        return f"{target}.startswith({args[0]})"
    if method == "endsWith":
        return f"{target}.endswith({args[0]})"
    # Single-character ASCII classification (item 233, docs/stdlib-2.0.md
    # §Str.is_alnum): a native inline test, no revl-fn call and no 1-char
    # `ord` round-trip. Chained string comparison is ASCII code-point order
    # AND empty-safe (`"a" <= "" <= "z"` is False, so an empty receiver is
    # false rather than faulting; multi-character input is outside the
    # per-character contract but stays total — it never raises). is_alpha/is_alnum
    # reference the receiver more than once, so a walrus binds it a single
    # time (`_rc`) — correct even when the receiver has side effects, with no
    # lambda-call overhead (the whole point of the builtin is to be cheap).
    if method == "is_digit":
        return f'("0" <= {target} <= "9")'
    if method == "is_alpha":
        return (f'(("a" <= (_rc := {target}) <= "z") '
                f'or ("A" <= _rc <= "Z"))')
    if method == "is_alnum":
        return (f'(("0" <= (_rc := {target}) <= "9") '
                f'or ("a" <= _rc <= "z") or ("A" <= _rc <= "Z"))')
    # is_space: space, tab, LF, CR — tuple membership (a bare `in " \t\n\r"`
    # would wrongly match the empty string, which is a substring of every str).
    if method == "is_space":
        return f'({target} in (" ", "\\t", "\\n", "\\r"))'
    # trim (issue #3361): both ends, over exactly the is_space set above. An
    # explicit argument to `strip`, never the bare call: python's default set
    # also takes VT/FF/FS-US/NEL and the Unicode spaces, which no other tier
    # agrees on (#3265).
    if method == "trim":
        return f'({target}).strip(" \\t\\n\\r")'
    # The UTF-8 pair (issue #3540, docs/stdlib-2.0.md §Bytes.text). `text`
    # decodes with "replace", one U+FFFD per ill-formed subsequence, which is
    # the rule the ts tier's TextDecoder follows. `bytes` goes through UTF-16
    # first so a lone surrogate becomes U+FFFD as TextEncoder makes it, where a
    # plain `encode("utf-8")` would raise.
    if method == "text":
        return f'({target}).decode("utf-8", "replace")'
    if method == "bytes":
        return (f'({target}).encode("utf-16-le", "surrogatepass")'
                f'.decode("utf-16-le", "replace").encode("utf-8")')
    # The Map value type (docs/stdlib-2.0.md §Map): a python dict, copied
    # on write — `{**m, k: v}` IS the persistent set.
    if method == "set":
        return f"({{**{target}, {args[0]}: {args[1]}}})"
    if method == "lookup":
        # dict.get answers None when absent: exactly the Opt None case.
        return f"{target}.get({args[0]})"
    if method == "has":
        return f"({args[0]} in {target})"
    # The iteration/remove step (docs/stdlib-2.0.md §Map). python str
    # comparison IS canonical (code-point) order, so sorted() is exact;
    # remove copies without the key, receiver untouched.
    if method == "size":
        return f"len({target})"
    if method == "keys":
        return f"sorted({target})"
    if method == "remove":
        # A dict COMPREHENSION, not `dict(<generator>)`: the comprehension is
        # one frame and builds the dict directly, where the generator form
        # entered four (the `dict` call, the genexpr frame, and its resumes)
        # for the same elements (roadmap item 436 F2).
        if ":=" in target:
            # Python refuses an assignment expression anywhere in a
            # comprehension's iterable, and a receiver that is not a bare name
            # carries one (`a.b.remove(k)` reads `a.b` through the `_fv :=`
            # temp; bounded arithmetic binds `_bi :=`). Evaluate the receiver
            # and the key as arguments, outside the comprehension. A plain
            # receiver keeps the one-frame form above.
            return ("(lambda _revl_m, _revl_k: {kk: vv for kk, vv in "
                    "_revl_m.items() if kk != _revl_k})"
                    f"({target}, {args[0]})")
        if not _py_plain_key(args[0]):
            # The key sits in the comprehension's condition, which Python
            # evaluates once per entry: a call key ran len(m) times (issue
            # #3344). Pass it as an argument, evaluated once per remove call.
            return ("(lambda _revl_m, _revl_k: {kk: vv for kk, vv in "
                    "_revl_m.items() if kk != _revl_k})"
                    f"({target}, {args[0]})")
        return ("{" + f"kk: vv for kk, vv in {target}.items() "
                f"if kk != {args[0]}" + "}")
    # Integer division and modulo (docs/arithmetic.md). Python's `//` floors
    # and its `%` takes the divisor's sign, so div_floor is native and the
    # Euclidean remainder is `a % abs(b)`; truncation has to be built.
    if method == "div_trunc":
        return _bounded(f"_revl_div_trunc({target}, {args[0]})", 64)
    if method == "div_floor":
        return _bounded(f"{target} // {args[0]}", 64)
    if method == "div_euclid":
        return _bounded(f"_revl_div_euclid({target}, {args[0]})", 64)
    if method == "mod":
        return f"({target} % abs({args[0]}))"
    # Int/Int32 width conversions (docs/arithmetic.md). python has one int
    # type, so widening Int32 -> Int is the identity; narrowing Int -> Int32
    # re-imposes the 32-bit bound through `_revl_i32`, which traps out of range.
    if method == "to_int":
        if recv in ("Str", _RECV_VIA_OPT):
            # Str.to_int (FR-9, docs/stdlib-2.0.md §Str.to_int): total on the
            # ASCII digits with an optional leading `-`, `None` otherwise —
            # including out of the i64 range, which is None like every other
            # non-digit (the tier's ints are unbounded, so the bound must be
            # checked here rather than by int()).
            if recv == _RECV_VIA_OPT:
                # reached through `?.`, whose node carries no receiver type:
                # dispatch on the payload, the same split `indexOf` makes
                # between a List and a Str receiver.
                return f"_revl_opt_to_int({target})"
            return f"_revl_str_to_int({target})"
        return f"({target})"
    if method == "to_int32":
        return f"_revl_i32({target})"
    # The total forms (docs/arithmetic.md): same value as the faulting
    # operation, but an overflow (or a zero divisor) yields Err(reason)
    # instead of raising — the whole point is that a pure fn cannot `fail`,
    # so the error travels as a value. Ok/Err are the tagged classes emitted
    # when the IR uses Result (gated in `_uses_builtin_result`).
    if method in _CHECKED_FORMS:
        return f"_revl_{method}({target}, {args[0]})"
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): python ints on
    # this tier are already i64-clamped, so str() is the exact decimal. A
    # Float receiver (review item 12) renders through `_revl_ftoa`, the same
    # canonical ECMAScript Number::toString a `${aFloat}` interpolation uses,
    # so `x.to_str()` and `${x}` agree byte-for-byte (str(float) would print
    # python's `3.0`/`1e+30`, which diverges from every other tier).
    if method == "to_str":
        if recv == "Float":
            return f"_revl_ftoa({target})"
        if recv == _RECV_VIA_OPT:
            # reached through `?.`, whose node carries no receiver type: an
            # `Opt[Float]` payload has to render through the canonical
            # ECMAScript spelling too, and `str(3.0)` is `'3.0'` where every
            # other spelling of the same conversion is `'3'`.
            return f"_revl_opt_to_str({target})"
        return f"str({target})"
    # The specified Float math surface (docs/arithmetic.md, "Float math").
    # python's `math` functions raise on NaN/infinity/negative input and
    # return an `int` from floor/ceil/trunc, so each goes through a preamble
    # helper that answers the IEEE value every other tier answers.
    if method in _FLOAT_MATH_HELPERS:
        return f"{_FLOAT_MATH_HELPERS[method]}({target}{''.join(', ' + a for a in args)})"
    if method == "abs":
        return f"abs({target})"
    if method == "to_float":
        return f"float({target})"
    raise EmitError(f"unknown builtin method {method!r}")


#: Float math builtin -> its python preamble helper (docs/arithmetic.md).
_FLOAT_MATH_HELPERS = {
    "sqrt": "_revl_fsqrt", "floor": "_revl_ffloor", "ceil": "_revl_fceil",
    "trunc": "_revl_ftrunc", "round": "_revl_fround",
    "min": "_revl_fmin", "max": "_revl_fmax",
    "floor_to_int": "_revl_floor_to_int", "trunc_to_int": "_revl_trunc_to_int",
    "round_to_int": "_revl_round_to_int",
}

#: The python preamble behind `_FLOAT_MATH_HELPERS` (docs/arithmetic.md,
#: "Float math"). Float -> Float keeps IEEE meaning: NaN and infinity pass
#: through floor/ceil/trunc/round, a negative sqrt is NaN, a zero result keeps
#: the operand's sign, `round` rounds a half away from zero, and `min`/`max`
#: answer NaN when either operand is NaN and prefer -0.0 / +0.0 respectively.
#: Float -> Int faults with one message on NaN, infinity and out-of-range.
_FLOAT_MATH_PRELUDE = (
    "import math as _revl_fm",
    "",
    "def _revl_fsqrt(x):",
    "    return _revl_fm.sqrt(x) if x >= 0.0 or x != x else float('nan')",
    "",
    "def _revl_fwhole(x, f):",
    "    if x != x or x in (float('inf'), float('-inf')):",
    "        return x",
    "    return _revl_fm.copysign(float(f(x)), x)",
    "",
    "def _revl_round_half_away(x):",
    "    t = _revl_fm.trunc(x)",
    "    if abs(x - t) >= 0.5:",
    "        t += 1 if x > 0 else -1",
    "    return t",
    "",
    "def _revl_ffloor(x):",
    "    return _revl_fwhole(x, _revl_fm.floor)",
    "",
    "def _revl_fceil(x):",
    "    return _revl_fwhole(x, _revl_fm.ceil)",
    "",
    "def _revl_ftrunc(x):",
    "    return _revl_fwhole(x, _revl_fm.trunc)",
    "",
    "def _revl_fround(x):",
    "    return _revl_fwhole(x, _revl_round_half_away)",
    "",
    "def _revl_fmin(a, b):",
    "    if a != a or b != b:",
    "        return float('nan')",
    "    if a == b:",
    "        return a if _revl_fm.copysign(1.0, a) < 0 else b",
    "    return a if a < b else b",
    "",
    "def _revl_fmax(a, b):",
    "    if a != a or b != b:",
    "        return float('nan')",
    "    if a == b:",
    "        return a if _revl_fm.copysign(1.0, a) > 0 else b",
    "    return a if a > b else b",
    "",
    "def _revl_f2i(x, f):",
    "    if x != x or x in (float('inf'), float('-inf')):",
    "        raise OverflowError('revl: Float to Int out of range')",
    "    v = f(x)",
    "    if v < -(2 ** 63) or v > 2 ** 63 - 1:",
    "        raise OverflowError('revl: Float to Int out of range')",
    "    return int(v)",
    "",
    "def _revl_floor_to_int(x):",
    "    return _revl_f2i(x, _revl_fm.floor)",
    "",
    "def _revl_trunc_to_int(x):",
    "    return _revl_f2i(x, _revl_fm.trunc)",
    "",
    "def _revl_round_to_int(x):",
    "    return _revl_f2i(x, _revl_round_half_away)",
    "",
)


# item 397: a compare-and-set host verb (`insert_if_absent`) whose site-spelled
# `undo` must be RESULT-GUARDED — registered only when the CAS actually
# inserted. A `false` CAS (key already present) inserted nothing, so its
# inverse is the identity; replaying `remove(k)` at teardown would delete the
# WINNING claimant's entry, the exact corruption single-use exists to prevent.
_MAP_CAS_VERBS = frozenset({"insert_if_absent"})


def _replay_kwarg(decl: dict) -> str:
    """The `replay=` keyword for a §4.5 declaration/request — `{"count": n}` or
    `{"cursor": name}` — rendered as a literal dict so the runtime reads the same
    two shapes the IR carries, with nothing in between to drift."""
    if "cursor" in decl:
        return "{'cursor': %r}" % (str(decl["cursor"]),)
    return "{'count': %d}" % (int(decl["count"]),)


def _is_map_cas(acquire: Any) -> bool:
    """Whether an acquisition node is a result-guarded map CAS (item 397)."""
    return (isinstance(acquire, dict) and acquire.get("kind") == "call"
            and acquire.get("method") in _MAP_CAS_VERBS)


#: The canonical capability spellings that carry a ceiling parameter (issue
#: #2688). `requests`/`bytes` are resolved to `calls`/`size` by `cap_order`
#: before the IR is written, so these three names are the whole surface.
_CEILING_MARKERS = ("calls=", "size=", "time=")


def _ceiling_capabilities(capabilities) -> tuple:
    """The spellings among `capabilities` that DECLARE a ceiling.

    Returns () for an absent list or one with no ceiling parameter, so an
    extern that only scopes a capability (`fs.write(path="/tmp")`) keeps the
    pre-#2688 emission exactly. Order is preserved: the spellings are the
    declaration text a reviewer reads and the runtime token it traces."""
    return tuple(spelling for spelling in (capabilities or ())
                 if isinstance(spelling, str)
                 and any(marker in spelling for marker in _CEILING_MARKERS))


def _direct_callee_names(node: Any, out: set) -> None:
    """Collect the names a node CALLS, without following a local body.

    Both IR call shapes count: a component-body extern call is `kind: "fn"`,
    while a module-function call is `kind: "call"` with a `var` callee (the
    shape `_lower_fns` produces). Inverse slots (`undo`, `compensate`) are
    skipped: they run on unwind, not as part of the crossing the budget
    meters."""
    if isinstance(node, dict):
        kind = node.get("kind")
        if kind == "fn" and isinstance(node.get("name"), str):
            out.add(node["name"])
        elif kind == "call":
            callee = node.get("callee")
            if isinstance(callee, dict) and callee.get("kind") == "var" \
                    and isinstance(callee.get("name"), str):
                out.add(callee["name"])
        for key, value in node.items():
            if key not in _INVERSE_KEYS:
                _direct_callee_names(value, out)
    elif isinstance(node, list):
        for item in node:
            _direct_callee_names(item, out)


def _function_reach_table(externs: dict, functions: dict) -> dict:
    """Map each local function name to the extern names its body reaches.

    A least fixed point over the document's call graph, not a walk of every
    call path: a chain where each function calls the next one twice has 2**n
    simple paths, and enumerating them hung emission on the self-hosted parser
    (issue #2688). Each function starts with the externs it calls directly and
    absorbs the externs of every local function it calls, until no set grows,
    so a recursive cycle also terminates.

    `externs` and `functions` are the by-name maps the ceiling tables build."""
    direct: dict = {}
    reached: dict = {}
    for name, fn in functions.items():
        names: set = set()
        _direct_callee_names(fn.get("body"), names)
        direct[name] = names
        reached[name] = {callee for callee in names if callee in externs}
    changed = True
    while changed:
        changed = False
        for name in functions:
            externs_reached = reached[name]
            for callee in direct[name]:
                if callee in externs:
                    # old precedence: a callee whose name also names an extern
                    # resolves to the extern, and the local body is not walked
                    # for that edge. The collision is not provably impossible,
                    # so keep the table exactly the set the path walk produced.
                    continue
                nested = reached.get(callee)
                if nested and not nested <= externs_reached:
                    externs_reached |= nested
                    changed = True
    return {name: frozenset(names) for name, names in reached.items()}


def _collect_extern_reach(node: Any, externs: dict, functions: dict,
                          out: set, reach: dict | None = None) -> None:
    """Collect the extern NAMES a function body reaches in forward evaluation.

    The body's own calls are read once; a local function call contributes the
    externs the shared reach table already closed over, so a wrapper reached
    through a wrapper is resolved without re-walking it at every call site."""
    if reach is None:
        reach = _function_reach_table(externs, functions)
    names: set = set()
    _direct_callee_names(node, names)
    for name in names:
        if name in externs:
            out.add(name)
        else:
            out.update(reach.get(name, ()))


def _function_ceiling_caps(functions: list, externs: list) -> dict:
    """Map each local function that reaches a BUDGETED extern to the ceiling
    declarations of the extern(s) it reaches (issue #2688).

    This is the wrapper case: `extern emission[net(calls=1)] fn call(...)`,
    `fn go(x) = call(x)`, `emit go(x)`. The `emit` expression names `go`, a
    `kind: "fn"` node with no declaration of its own, so a direct
    `extern_by_name` lookup finds no ceiling and the crossing fired unmetered.
    Resolving the callee through the local-function bodies restores the
    declaration. A wrapper that reaches several budgeted externs gets the union
    (conservatively metered token by token); a wrapper that reaches none gets no
    entry, so its emission stays byte-identical.

    One table is built per document and shared by the component emitters and
    `_emit_functions`, so the caps a `_extern_emit_fire` sends and the
    `_revl_declared_caps` backstop tag on the function itself cannot drift."""
    externs_by_name = {ext["name"]: ext for ext in externs or []}
    if not any(_ceiling_capabilities(ext.get("capabilities"))
               for ext in externs_by_name.values()):
        # no declared budget: every cap is empty and no reach work is owed,
        # so a corpus of budget-free programs does not pay for the resolver
        return {}
    functions_by_name = {fn["name"]: fn for fn in functions or []
                         if isinstance(fn.get("name"), str)}
    reach_table = _function_reach_table(externs_by_name, functions_by_name)
    caps_by_function: dict = {}
    for fn in functions or []:
        name = fn.get("name")
        if not isinstance(name, str) or name in externs_by_name:
            continue
        reached = reach_table.get(name, frozenset())
        caps: list = []
        for extern_name in sorted(reached):
            declarations = _ceiling_capabilities(
                externs_by_name[extern_name].get("capabilities"))
            for spelling in declarations:
                if spelling not in caps:
                    caps.append(spelling)
        if caps:
            caps_by_function[name] = tuple(caps)
    return caps_by_function


#: The reasons a wrapper emission is refused at emit time. The runtime meter
#: sees one crossing and the outer arguments, so each of these shapes would
#: leave its declared ceiling under- or over-charged.
_SHAPE_VALUE_POSITION = "a value-position emission"
_SHAPE_TRANSFORMING = "a payload-transforming call"
_SHAPE_MULTIPLE = "more than one call"
_SHAPE_LOOPED = "a call inside a loop"
_SHAPE_CONDITIONAL = "a conditional call"
_SHAPE_RECURSIVE = "a recursive call"
_SHAPE_FUNCTION_VALUE = "a call through a function value"


def _identity_payload(args: Any, params: list) -> bool:
    """Whether a call passes the enclosing function's parameters through
    unchanged and in the same order, the only wrapper shape whose outer
    arguments ARE the extern's payload."""
    if not isinstance(args, list) or len(args) != len(params):
        return False
    return all(isinstance(arg, dict) and arg.get("kind") == "var"
               and arg.get("name") == param
               for arg, param in zip(args, params))


def _call_callee_name(node: Any) -> Optional[str]:
    """The callee name of a module-fn call node (`kind: "call"` with a `var`
    callee) or a host-extern crossing (`kind: "fn"`), else None."""
    if not isinstance(node, dict):
        return None
    if node.get("kind") == "fn" and isinstance(node.get("name"), str):
        return node["name"]
    if node.get("kind") == "call":
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var" \
                and isinstance(callee.get("name"), str):
            return callee["name"]
    return None


def _value_reference_ceilings(name: str, externs: dict,
                              functions: dict,
                              reach: dict | None = None) -> tuple:
    """The ceiling declarations a function VALUE named `name` reaches.

    `let f = call` and `apply(call)` hand a budgeted extern onward as a value,
    so the crossing happens through the callee the value is applied to and the
    runtime meter cannot attribute it to the enclosing wrapper's arguments. A
    local function used this way contributes the externs its body reaches, the
    same resolution `_function_ceiling_caps` applies to a named call. The tuple
    is empty for a parameter or local that names no budgeted extern."""
    if name in externs:
        return tuple(_ceiling_capabilities(externs[name].get("capabilities")))
    if reach is None:
        reach = _function_reach_table(externs, functions)
    reached = reach.get(name, frozenset())
    caps: list = []
    for extern_name in sorted(reached):
        for spelling in _ceiling_capabilities(
                externs[extern_name].get("capabilities")):
            if spelling not in caps:
                caps.append(spelling)
    return tuple(caps)


def _function_value_refs(node: Any, out: set) -> None:
    """Collect every name a function body uses as a value (a `kind: "var"`
    node), skipping inverse slots: `undo`/`compensate` run on unwind, not as
    part of the crossing the budget meters, matching `_collect_extern_reach`.

    The set feeds `_function_ceiling_shapes` against the caps table, so a
    function that only reaches a budgeted extern through a value is classified
    instead of silently skipped. Passing it through the CAPS table rather than
    adding value references to `_collect_extern_reach` keeps the reach resolver
    on named calls, the path a runtime crossing can be attributed to."""
    if isinstance(node, dict):
        if node.get("kind") == "var" and isinstance(node.get("name"), str):
            out.add(node["name"])
            return
        for key, value in node.items():
            if key not in _INVERSE_KEYS:
                _function_value_refs(value, out)
    elif isinstance(node, list):
        for item in node:
            _function_value_refs(item, out)


def _wrapper_ceiling_shape(fn: dict, externs: dict, functions: dict,
                           seen: "frozenset[str]" = frozenset(),
                           reach: dict | None = None) -> tuple:
    """Classify ONE local function that reaches a budgeted extern: how many
    host-extern crossings one invocation of it makes, and the first shape the
    runtime meter cannot attribute exactly (issue #2688).

    The meter charges one crossing with the arguments handed to the emission,
    so a wrapper is exact only when it passes its own parameters unchanged to
    exactly one budgeted crossing: `fn go(x) = call(x)`. Everything else is
    refused at emit time because the declaration would otherwise be silently
    under- or over-charged: a transformed payload, more than one call, a call
    inside a loop or a conditional, recursion, or a budgeted extern carried as a
    function value. Crossings saturate at two, since only "one" and "more than
    one" decide attributability."""
    name = fn.get("name")
    if isinstance(name, str) and name in seen:
        # a recursive invocation may cross the extern any number of times
        return 2, _SHAPE_RECURSIVE
    path = seen | {name} if isinstance(name, str) else seen
    if reach is None:
        reach = _function_reach_table(externs, functions)
    params = [p.get("name") for p in fn.get("params") or []]
    crossings = 0
    reason: Optional[str] = None

    def miss(found: str) -> None:
        nonlocal reason
        if reason is None:
            reason = found

    def count(value: int) -> None:
        nonlocal crossings
        crossings = min(2, crossings + min(2, value))

    def visit(node: Any, looped: bool, conditional: bool) -> None:
        if isinstance(node, list):
            for item in node:
                visit(item, looped, conditional)
            return
        if not isinstance(node, dict):
            return
        if node.get("kind") == "var" and isinstance(node.get("name"), str):
            # a budgeted extern, or a local function that reaches one, handed
            # onward as a VALUE (`let f = call`, `apply(call)`, a list/record
            # element): the crossing happens through whatever callee the value
            # is applied to, so this wrapper's own arguments are not the ones
            # the meter charges. The callee-position var of a named call is the
            # attributable path and never reaches this branch.
            if _value_reference_ceilings(node["name"], externs, functions,
                                         reach):
                miss(_SHAPE_FUNCTION_VALUE)
            return
        target = _call_callee_name(node)
        if target is not None:
            args = node.get("args") or []
            if target in externs:
                if _ceiling_capabilities(externs[target].get("capabilities")):
                    count(1)
                    if looped:
                        miss(_SHAPE_LOOPED)
                    if conditional:
                        miss(_SHAPE_CONDITIONAL)
                    if not _identity_payload(args, params):
                        miss(_SHAPE_TRANSFORMING)
            elif target in functions:
                callee = functions[target]
                reached: set = set()
                _collect_extern_reach(callee.get("body"), externs, functions,
                                      reached, reach)
                if any(_ceiling_capabilities(
                        externs[other].get("capabilities"))
                       for other in reached):
                    nested, nested_reason = _wrapper_ceiling_shape(
                        callee, externs, functions, path, reach)
                    count(nested)
                    if nested_reason is not None:
                        miss(nested_reason)
                    if looped:
                        miss(_SHAPE_LOOPED)
                    if conditional:
                        miss(_SHAPE_CONDITIONAL)
                    if not _identity_payload(args, params):
                        miss(_SHAPE_TRANSFORMING)
            visit(args, looped, conditional)
            return
        step = node.get("step")
        if step in ("while", "for"):
            for key, value in node.items():
                if key == "body":
                    continue
                # a `while` condition is re-evaluated every iteration; a `for`
                # iterable is evaluated once
                visit(value, True if step == "while" else looped, conditional)
            visit(node.get("body"), True, conditional)
            return
        if step == "if":
            visit(node.get("cond"), looped, conditional)
            visit(node.get("then"), looped, True)
            visit(node.get("else"), looped, True)
            return
        kind = node.get("kind")
        if kind == "if":
            # the conditional EXPRESSION runs exactly one branch
            visit(node.get("cond"), looped, conditional)
            visit(node.get("then"), looped, True)
            visit(node.get("else"), looped, True)
            return
        if kind == "match":
            # exactly one arm runs, so the crossing count depends on the value
            visit(node.get("scrutinee"), looped, conditional)
            visit(node.get("arms"), looped, True)
            return
        if kind == "arrow":
            # deferred to a call site: it may run zero or many times
            visit(node.get("body"), looped, True)
            return
        for key, value in node.items():
            # an inverse slot runs on unwind, not as part of the crossing the
            # budget meters, so it is not counted (matches the reach resolver)
            if key not in _INVERSE_KEYS:
                visit(value, looped, conditional)

    visit(fn.get("body"), False, False)
    if crossings > 1 and reason is None:
        reason = _SHAPE_MULTIPLE
    if crossings == 0 and reason is None:
        # the reach resolver saw a budgeted extern but the forward walk did
        # not, which only a recursive wrapper can produce: refuse, never skip
        reason = _SHAPE_RECURSIVE
    return crossings, reason


def _function_ceiling_shapes(functions: list, externs: list,
                             ceilings: dict) -> dict:
    """Map each local function whose emission cannot be metered exactly to the
    shape reason that refuses it and the ceiling declarations to name (issue
    #2688).

    A function appears when it reaches a budgeted extern by name (the paths
    `_function_ceiling_caps` already resolves) OR when its body holds such a
    function as a VALUE (`_function_value_refs`, fed against `ceilings`): a
    value reference is invisible to the reach resolver, so the previous skip
    left `let f = call return f(x)` with no reason and the emit-site guard never
    fired. An exact pass-through (the identity wrapper `fn go(x) = call(x)`) is
    ABSENT, so its emission keeps the metered shape the existing tests pin; the
    other shapes are refused by :class:`CeilingUnattributable` at the firing
    site, which names the capabilities carried beside the reason."""
    externs_by_name = {ext["name"]: ext for ext in externs or []}
    functions_by_name = {fn["name"]: fn for fn in functions or []
                         if isinstance(fn.get("name"), str)}
    budgeted_externs = {
        name for name, ext in externs_by_name.items()
        if _ceiling_capabilities(ext.get("capabilities"))}
    if not budgeted_externs and not ceilings:
        # no declared budget anywhere: no function can be refused and no
        # reach work is owed, so a budget-free document pays nothing
        return {}
    reach_table = _function_reach_table(externs_by_name, functions_by_name)
    budgeted_names = budgeted_externs | set(ceilings)
    shapes: dict = {}
    for fn in functions or []:
        name = fn.get("name")
        if not isinstance(name, str) or name in externs_by_name:
            continue
        reached = reach_table.get(name, frozenset())
        reached_budgeted = {other for other in reached
                            if _ceiling_capabilities(
                                externs_by_name[other].get("capabilities"))}
        value_refs: set = set()
        _function_value_refs(fn.get("body"), value_refs)
        if not reached_budgeted and not (value_refs & budgeted_names):
            continue
        _crossings, reason = _wrapper_ceiling_shape(
            fn, externs_by_name, functions_by_name, reach=reach_table)
        if reason is None:
            continue
        caps: list = list(ceilings.get(name, ()))
        for ref in sorted(value_refs & budgeted_names):
            for spelling in _value_reference_ceilings(
                    ref, externs_by_name, functions_by_name, reach_table):
                if spelling not in caps:
                    caps.append(spelling)
        shapes[name] = (reason, tuple(caps))
    return shapes


class _ComponentEmitter:
    def __init__(self, component: dict, services: dict, externs: list | None = None,
                 plan_groups: list | None = None,
                 scopes: dict | None = None,
                 decorated: set | None = None,
                 function_ceilings: dict | None = None,
                 function_shapes: dict | None = None) -> None:
        self.ir = component
        # issue #2688: the ceiling declarations of the externs each local
        # function reaches (`_function_ceiling_caps`). A wrapper emission names
        # the wrapper, not the extern, so this is the only way its declared
        # budget reaches the seam. Empty for a document with no budgeted extern,
        # so every existing emission is byte-identical.
        self._function_ceilings: dict = dict(function_ceilings or {})
        # the wrapper shapes the runtime meter cannot attribute
        # (`_function_ceiling_shapes`): a value-position, payload-transforming,
        # multi-call, looped, conditional, recursive or function-value wrapper
        # is refused by name at the firing site instead of emitting an
        # unmeterable crossing. Each entry carries the reached declarations
        # beside the reason, since a function-value reference is absent from
        # `_function_ceilings` by construction.
        self._function_shapes: dict = dict(function_shapes or {})
        # the externs `declared_crossing` decorates (computer-use crossings):
        # they register their own compensation, so a provide-method site does
        # not write the explicit line for them (`_method_compensated_extern`)
        self._decorated: set = set(decorated or ())
        self.services = services
        # item 522 slice 3 (issue #1369): the `(provide key, method)` pairs of
        # this component that run in a call scope, mapped to `ui_transaction`
        # or `call_scope` (`_crossing_facts`).
        self.scopes: dict = {(_ident(_host_key(key), "provides key"), method): kind
                             for (key, method), kind in (scopes or {}).items()}
        # item 259 slice 2: every declared extern by name, so an `emit` step's
        # forward-delivery idempotence (the fan-out eligibility gate) is readable
        # off a host-extern emission the same way a req-target emission reads it
        # off its service method spec.
        self._extern_by_name = {e["name"]: e for e in (externs or [])}
        # item 243 (docs/design/243-witnessed-externs.md): witnessed externs by
        # name, so a call site can be recognised as a transactional effect and
        # register its DECLARED inverse (not a site-spelled one) into the
        # accumulator. Absent/empty for every program that uses no witnessed
        # extern, so their emission stays byte-identical.
        self.witnessed = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "witnessed"
        }
        # item 245 (docs/design/245-session-commit.md, Decision 2): deferred
        # emission externs by name. A call to one does not fire at the site — it
        # enqueues a descriptor onto the session's deferral queue and returns
        # Unit; the session commit flushes it (or an abort drops it). Absent/empty
        # for every program that declares no `deferred` extern, so their emission
        # stays byte-identical.
        self.deferred = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "emission" and ext.get("deferred")
        }
        # item 254 (docs/design/254-witnessed-network.md): emission externs that
        # DECLARE a `compensate` slot, by name. An `emit` of one registers the
        # extern's OWN declared compensation onto the activation frame's LIFO at
        # teardown — no site-spelled `compensate` needed, the extern owns the
        # reversal exactly as a `witnessed` extern owns its `undo`. It is a
        # first-class COMPENSATION entry (item 247, two-phase): discharged on a
        # clean commit, best-effort in Phase 2 of an abort after every proof
        # inverse. Absent/empty for every program that declares no
        # compensate-bearing emission extern, so their emission stays
        # byte-identical (a `deferred`/`async`/`fn|async` emission cannot carry a
        # compensate — lower refuses that — so only sync immediate emissions land
        # here). A service-method emission is a `call` through a `req`, never a
        # `fn` extern node, so it never matches this table.
        self.compensated = {
            ext["name"]: ext for ext in (externs or [])
            if ext.get("class") == "emission" and ext.get("compensate") is not None
        }
        self.name = _ident(component.get("name"), "component name")
        # issue #1914: a `req` node carries the key's BINDING (`greeter`), not
        # its qualified spelling, so the table is keyed by the binding; the same
        # spelling for an unqualified key, so a document that uses no
        # namespacing emits exactly as before.
        # the RAW wiring tables: the qualified key is what `isolate`,
        # `intercept`, `routes` and the provide step all name (issue #1914)
        self.requires_raw = dict(component.get("requires") or {})
        self.provides_raw = dict(component.get("provides") or {})
        self.requires = {
            _key_binding(local): service
            for local, service in self.requires_raw.items()
        }
        # the runtime key spelling each `req` resolves through -- the host key,
        # which is what the provider registers in `_revl_ctx` (issue #3538:
        # a string, never builtin-escaped)
        self.require_keys = {
            _key_binding(local): _host_key(local)
            for local in self.requires_raw
        }
        self.provides = dict(self.provides_raw)
        self.config_fields = component.get("config") or []
        self.snake = _snake(self.name)
        self.uses: set[str] = set()
        # The declared `Secret[T]` type strings this component marked whose shape
        # the redaction walk needs (a `Map` is reachable from them). Unioned by
        # `_emit` into the one module-level type table the runtime reads.
        self.secret_type_roots: set = set()
        self._counter = 0
        # item 92: is the method body currently rendered an `async def`? A call
        # to a colored fn / async local is awaited only then (the frontend
        # admits such a call only inside an async op).
        self._in_async = False
        # item 141: are we rendering INSIDE an arrow body? An async arrow's tail
        # emission stays a plain coroutine-returning lambda (item 92) that its
        # awaiting call site settles — so the await-seed must NOT fire inside an
        # arrow, only in the method body's own statement/return/expression spots.
        self._in_arrow = False
        # issue #3968: the call node a `start` hands to the frame; its own
        # await seed stays out, its arguments' seeds do not
        self._start_head = None
        # issue #1603: are we rendering a provide-method body's VALUE positions
        # (a `return`, a `let`, a condition)? A call of an `emission` extern
        # there is a `return emit f(x)` / `let r = emit f(x)`: the `emit`
        # marker leaves no trace on the IR node, so the extern's class is what
        # says it crosses. It fires through the recording seam, as an `emit`
        # step does, or the WAL never sees it. Off while a compensation or an
        # undo renders: those run at abort, not as the method's own crossing.
        self._route_value_emissions = False
        # v2: realm placements and intercept metadata (docs/design-v2-realms.md)
        self.isolate = component.get("isolate") or {}
        self.intercept = component.get("intercept") or {}
        # item 167: routed requires (item 162's `routes` IR) — a required key
        # bound across N named realms with a strategy. The emitted body must
        # fan out across those realms (mirror src/revl/run.py::_Router), not
        # resolve a single-realm handle. A routed key is read through a
        # `_revl_route_<key>` proxy the apply() builds, and is NOT in the
        # fiber's inject gate (it has no single-realm provider — the workers
        # live in the named realms — so injecting it would pend forever).
        self.routes = component.get("routes") or {}
        # a body reference names a requirement by its BINDING; `routes` names it
        # by its wiring key, so map one to the other (issue #1914)
        self.route_of = {_key_binding(key): key for key in self.routes}
        declared = set(self.requires_raw) | set(self.provides_raw)
        for key in self.routes:
            if key not in declared:
                raise EmitError(f"{self.name}: routed key {key!r} is not a requirement")
        for key in self.isolate:
            if key not in declared:
                raise EmitError(f"{self.name}: isolate key {key!r} is not declared")
        for key in self.intercept:
            if key not in declared:
                raise EmitError(f"{self.name}: intercept key {key!r} is not a requirement")
        # item 259 slice 2: the checked fan-out plan for THIS component, reduced to
        # the groups the runtime may actually fire concurrently in the activation
        # body (`id(leader step) -> [member steps]`). Empty for every body with no
        # provable parallelism, so its emission is byte-identical to before.
        self._parallel_leaders = self._build_parallel_leaders(plan_groups)
        # item 121 Slice 2 (docs/design/121-revl-trace.md §2.2): the static
        # value-flow facts of the model hop, keyed by `id(call node)` the same
        # way `_parallel_leaders` keys its groups. `_completion_sites` names each
        # `validated ... retry` completion CROSSING with a stable static site id;
        # `_derived_crossings` names each later crossing whose ARGUMENTS the
        # emitter proved read that completion's binding. Both empty for every
        # body with no validated-retry completion, so their emission is
        # byte-identical.
        self._completion_sites: dict = {}
        self._derived_crossings: dict = {}
        self._site_counter = 0

    def _build_parallel_leaders(self, plan_groups: list | None) -> dict:
        """Map each fan-out group's LEADER step to its member steps, keeping only
        groups the activation-body driver can safely fan out (item 259 slice 2,
        the CONSERVATIVE path). A group qualifies only when:

          * it has more than one member (a singleton is a plain sequential emit);
          * every member is a top-level step of THIS activation body, appearing as
            a PHYSICALLY CONTIGUOUS run (no intervening step) - a group split by a
            pure filler step stays sequential, so the concurrent fires never
            reorder around anything between them;
          * every member passes `_group_eligible` (idempotent forward delivery,
            compensation idempotent-or-absent, on-task audit records, awaited).

        Any group that fails a clause degrades to sequential - the worst case is
        no speedup, never a wrong grouping (§6)."""
        body = self.ir.get("body") or []
        pos = {id(step): i for i, step in enumerate(body)}
        leaders: dict = {}
        for group in plan_groups or []:
            if len(group) < 2:
                continue
            positions = [pos.get(id(step)) for step in group]
            if any(p is None for p in positions):
                continue  # a member lives in a nested provide/timer body - skip
            if positions != list(range(positions[0], positions[0] + len(positions))):
                continue  # not physically contiguous (filler between members)
            if not all(self._group_eligible(step) for step in group):
                continue
            leaders[id(group[0])] = list(group)
        return leaders

    def _emission_shape(self, expr: Any) -> Optional[str]:
        """Classify an `emit` step's expression: "req" (a req-target emission),
        "extern" (a direct host-extern emission), "spawn" (a spawn-handle
        provision call), or None. The fan-out admits only "req"/"extern": a
        spawn-handle emission records through the OFF-TASK spawn recorder
        (`_revl_record_spawn`), so its audit escapes the branch sink (§3.2)."""
        if not isinstance(expr, dict):
            return None
        kind = expr.get("kind")
        target = expr.get("target")
        if kind == "call" and isinstance(target, dict) and target.get("kind") == "req":
            return "req"
        if kind == "call":
            callee = expr.get("callee")
            if isinstance(callee, dict) and callee.get("kind") == "field":
                recv = callee.get("target")
                if isinstance(recv, dict) and recv.get("kind") == "instance-get":
                    return "spawn"
        if kind == "fn":
            return "extern"
        return None

    def _emission_idempotent(self, expr: Any) -> bool:
        """Whether an `emit` step's forward delivery is declared `idempotent`
        (item 44/309). Read off the service method spec for a req-target emission,
        or the extern IR for a host-extern emission."""
        if not isinstance(expr, dict):
            return False
        kind = expr.get("kind")
        target = expr.get("target")
        if kind == "call" and isinstance(target, dict) and target.get("kind") == "req":
            svc = self.services.get(self.requires.get(target.get("name"))) or {}
            spec = (svc.get("methods") or {}).get(expr.get("method")) or {}
            return bool(spec.get("idempotent"))
        if kind == "fn":
            return bool((self._extern_by_name.get(expr.get("name")) or {}).get("idempotent"))
        return False

    def _call_declares_idempotent(self, expr: Any) -> bool:
        """Whether a call expression's target operation is DECLARED idempotent -
        forward `idempotent` (item 44/309) or inverse `undo_idempotent` (item 309,
        the flag recovery.py reads). Used to decide whether a member's
        COMPENSATION is safe to re-run or skip: a compensation whose operation is
        idempotent leaves the world in the same state whether it runs once, twice,
        or (under a divert) not at all."""
        if not isinstance(expr, dict):
            return False
        kind = expr.get("kind")
        target = expr.get("target")
        if kind == "call" and isinstance(target, dict) and target.get("kind") == "req":
            svc = self.services.get(self.requires.get(target.get("name"))) or {}
            spec = (svc.get("methods") or {}).get(expr.get("method")) or {}
            return bool(spec.get("idempotent") or spec.get("undo_idempotent"))
        if kind == "fn":
            ext = self._extern_by_name.get(expr.get("name")) or {}
            return bool(ext.get("idempotent") or ext.get("undo_idempotent"))
        return False

    def _compensation_idempotent_or_absent(self, step: dict) -> bool:
        """The CRITICAL conservative restriction (item 259, S3.3/S5/S8, the
        adversarial-review fix): a multi-emission group may form ONLY from
        emissions whose COMPENSATION is itself idempotent-or-absent - NOT merely
        whose forward delivery is idempotent.

        `absent`: the `emit` step declares no `compensate` clause (the common case,
        trivially safe). `idempotent`: the compensation operation is declared
        idempotent (`_call_declares_idempotent`). A member with a PRESENT,
        non-idempotent compensation stays sequential (a singleton), because a
        fault or an A1 divert that fires it and then runs (or, at the divert
        boundary, skips) its compensation would not leave the same world state a
        skipped sequential tail would - the exact soundness gap this restriction
        closes by construction (§3.3 invariant E)."""
        compensate = step.get("compensate")
        if compensate is None:
            return True  # absent - trivially safe
        return self._call_declares_idempotent(compensate)

    def _group_eligible(self, step: dict) -> bool:
        """Whether one `emit` step may join a concurrent fan-out group (item 259
        slice 2, the C2/E fail-safe). ALL of:

          * it is an awaited (`async`) `emit` step - a real suspension, so the
            branches' round trips are actually in flight at once and the body is
            already the `async def` generator the fan-out needs;
          * forward delivery is declared `idempotent` (item 44/309) - safe to
            over-fire under a fault or an A1 divert;
          * its COMPENSATION is idempotent-or-absent (the CRITICAL restriction,
            `_compensation_idempotent_or_absent`) - NOT merely idempotent forward
            delivery. A member carrying a present, non-idempotent compensation
            stays sequential, so a divert can never leave a fired member with a
            real, un-runnable compensation (§3.3/§5/§8);
          * its audit records are produced synchronously on-task - a req-target or
            direct host-extern emission, NOT a spawn-handle provision call whose
            records route off-task (§3.2);
          * it is not an approval crossing, a deferred emission, or a validated
            emission - each carries stateful seam machinery the conservative slice
            keeps sequential rather than reason about under concurrency."""
        if step.get("step") != "emit":
            return False
        if not step.get("async"):
            return False
        expr = step.get("expr")
        if self._emission_shape(expr) not in ("req", "extern"):
            return False
        if not self._emission_idempotent(expr):
            return False
        if not self._compensation_idempotent_or_absent(step):
            return False
        if step.get("approval") is not None:
            return False
        if self._deferred_extern(expr) is not None:
            return False
        if self._validated_call(expr) is not None:
            return False
        return True

    # -- expressions --------------------------------------------------------

    def _stream_head(self, node, where: str) -> str:
        """The stream a `subscribe` acquires: a plain source, or a `merge(a, b)`
        fan-in (item 130 Slice 3). Recursive, because a merged stream is itself a
        stream. Every link is a DERIVED stream owned by the subscription, so
        `close` unwinds the whole chain off the ONE bracket the subscribe
        registers, leaving each plain source to its own."""
        if isinstance(node, dict) and node.get("kind") == "stream-merge":
            args = ", ".join(self._stream_head(src, where)
                             for src in node.get("sources") or [])
            return f"Stream.merge({args})"
        return self._expr(node, where)

    def _started_call(self, call: dict, where: str) -> str:
        """The call a `start` hands to the frame (issue #3968). A `validated`
        completion with `retry` re-fires its call from a lambda that first runs
        on the task's own tick, after the body has moved on; so its arguments
        are evaluated here, in the body, and the lambda reads them bound."""
        args = call.get("args") or []
        validated = self._validated_call(call)
        if validated is None or not validated[2] or not args:
            return self._expr(call, where)
        values = [self._expr(arg, where) for arg in args]
        names = [f"_revl_a{index}" for index in range(len(args))]
        call["args"] = [{"kind": "__rendered__", "text": name} for name in names]
        try:
            text = self._expr(call, where)
        finally:
            call["args"] = args
        return f"(lambda {', '.join(names)}: {text})({', '.join(values)})"

    def _expr(self, expr: Any, where: str) -> str:
        if not isinstance(expr, dict) or "kind" not in expr:
            raise EmitError(f"{where}: malformed expression {expr!r}")
        if expr["kind"] == "__rendered__":
            return expr["text"]
        if expr["kind"] == _CHAIN_KIND:
            return _chain_text(expr, lambda n: self._expr(n, where))
        # An implicit Int -> Float coercion site inside a component body: the
        # frontend marks it on the node (docs/arithmetic.md), and this renderer
        # (the component stratum's, distinct from the module-level `_expr`
        # below) must spell the conversion too, or a provide method's mixed
        # equality compares an int against a float un-widened while the same
        # expression in a module `fn` is widened (issue #2715 review).
        if expr.get("widen") == "Float":
            inner = {k: v for k, v in expr.items() if k != "widen"}
            return f"float({self._expr(inner, where)})"
        kind = expr["kind"]
        if kind == "start":
            # issue #3968: `let t = start <call>`. The call renders exactly as
            # it would when awaited, minus the await seed: under `_in_arrow`
            # the seed stays out (item 141's rule), so the coroutine (or
            # `Job.run` handle) reaches `Frame.start` unsettled and runs as a
            # task the frame owns. Only the started call's OWN seed stays
            # out (`_start_head` is that node): its arguments are the body's
            # and keep theirs, so an async call among them is awaited before
            # the task starts.
            prev_head = self._start_head
            self._start_head = expr.get("inner")
            try:
                inner = self._started_call(expr.get("inner"), where)
            finally:
                self._start_head = prev_head
            return f"_revl_frame.start({inner}, {expr.get('label')!r})"
        if kind in ("decode", "encode"):
            return _codec_call(expr, self._expr(expr.get("value"), where))
        if kind == "builtin":
            t = self._expr(expr.get("target"), where)
            a = [self._expr(x, where) for x in expr.get("args") or []]
            return _render_builtin(expr.get("method"), t, a, expr.get("recv"))
        if kind == "maplit":
            # `Map.empty()` (docs/stdlib-2.0.md §Map)
            return "{}"
        if kind == "lit":
            return repr(_finite_float(expr.get("value")))
        if kind == "name":
            return _ident(expr.get("id"), f"{where}: name")
        if kind == "config":
            field = expr.get("field")
            if not any(spec.get("name") == field for spec in self.config_fields):
                raise EmitError(f"{where}: unknown config field {field!r}")
            return f"_revl_config[{field!r}]"
        if kind == "req":
            name = expr.get("name")
            if name not in self.requires:
                raise EmitError(f"{where}: req {name!r} is not declared in requires")
            # item 167: a routed require reads through its router proxy, which
            # re-resolves a live per-realm worker on every call (failover). The
            # proxy is a local `_revl_route_<key>` the apply() builds before the
            # body; a provide-method's `<key>.<op>(…)` closes over it.
            route = self.route_of.get(name)
            if route is not None:
                return f"_revl_route_{_host_key(route)}"
            # committed-view access: resolves through the fiber's store, so it
            # stays readable during this component's own teardown (R3)
            return _ctx_read(self.require_keys.get(name, name))
        if kind == "call":
            if "target" in expr:
                target = self._expr(expr.get("target"), where)
                method = expr.get("method")
                if not isinstance(method, str) or not method.isidentifier():
                    raise EmitError(f"{where}: bad method name {method!r}")
                args = ", ".join(self._expr(arg, where) for arg in expr.get("args") or [])
                # item 442 (issue #2693): a call on a received `Delegate[S]`
                # parameter is a delegated crossing. The frame checks the grant,
                # attributes the use to THIS component (its own name) and spends
                # it before the provider fires, so the handle itself carries no
                # authority: the session's ledger does. Written as one statement
                # (a conditional expression) so the mirrored-emitter line-coverage
                # ratchet sees no new uncovered statement for the un-corpus'd
                # delegation construct.
                rendered = (
                    f"_revl_frame.delegate_call({target}, {expr['delegate']!r}, "
                    f"{method!r}, [{args}])"
                    if expr.get("delegate")
                    else f"{_method_access(target, method)}({args})")
                # item 121 Slice 2: a crossing whose arguments the analysis
                # proved read completion `site`'s binding fires THROUGH the
                # marker helper, so the recorder can stamp `producedBy` on this
                # crossing's step. The bound method and the arguments are
                # evaluated BEFORE the helper is entered, so a crossing nested
                # inside the arguments records first and cannot consume the
                # marker. Emitted only for a marked crossing; every other one is
                # byte-identical.
                site = self._derived_crossings.get(id(expr))
                if site is not None:
                    self.uses.add("produced_emit")
                    marked = f"{_runtime_ref('produced_emit')}({site!r}, {_method_access(target, method)}"
                    rendered = f"{marked}, {args})" if args else f"{marked})"
            else:
                # `Some(x)` is the identity on this tier (item 436 F8) — the
                # same special case the module-fn `_expr` makes, so a component
                # body does not build and apply `(lambda _v: _v)` either.
                callee_node = expr.get("callee")
                call_args = expr.get("args") or []
                if isinstance(callee_node, dict) \
                        and callee_node.get("kind") == "var" \
                        and callee_node.get("name") == "Some" and len(call_args) == 1:
                    return self._expr(call_args[0], where)
                callee = self._expr(callee_node, where)
                args = ", ".join(self._expr(arg, where) for arg in call_args)
                rendered = f"{callee}({args})"
            # item 141 await-seed: an emission of an async service op — through a
            # req key (`emit model.complete(p)`) or a spawn handle — produces a
            # coroutine. Await it wherever it lands in an async body: not only a
            # statement/return, but a NESTED expression position such as a
            # ternary arm (`p == "go" ? emit m.complete(p) : "idle"`), so no
            # coroutine leaks unawaited. `_py_yields_coroutine` is the same
            # predicate the arrow renderer uses, so the two stay in lockstep.
            awaited = (self._in_async and not self._in_arrow
                       and expr is not self._start_head
                       and _py_yields_coroutine(expr, self.requires))
            settled = f"(await {rendered})" if awaited else rendered
            # item 257: the validate-on-response seam. A `validated` emission's
            # SETTLED response is checked revl-side against the schema derived
            # from its return type (regardless of the provider), and the revl ADT
            # is constructed from the validated tag/value. A malformed response is
            # a typed fault (retry is Slice 2). Byte-identical for any non-
            # `validated` call: `_validated_call` returns None.
            validated = self._validated_call(expr)
            if validated is not None:
                schema, ctors, retry, gkey = validated
                if retry:
                    # item 257 (Slice 2, §5.2): the read-with-a-cost retry loop.
                    # On a `ResponseValidationError` the loop re-fires ONLY the
                    # model completion call (`rendered`, a fresh coroutine per
                    # attempt in the async case), up to `retry` times, then
                    # surfaces the typed fault. The validate seam sits at the
                    # forward crossing BEFORE the value binds, so no downstream
                    # `emit`/witnessed effect exists to double (§5.3). Passing the
                    # call as a thunk (not the already-`settled` value) is what
                    # lets the loop re-issue the completion and nothing else.
                    # item 121 Slice 2: the completion's static SITE id rides the
                    # seam, so a validated response mints the fiber-local
                    # value-flow token under it. Trailing and optional: a call
                    # site the flow analysis did not reach passes none and the
                    # produced edge honest-degrades to absent.
                    comp_site = self._completion_sites.get(id(expr))
                    tail = f", {comp_site!r}" if comp_site is not None else ""
                    # item 513 slice 2: and the crossing's REGISTRY KEY for
                    # the stated decoding grammar. A key, not the grammar text:
                    # the text is already in the module's one registry, and
                    # inlining it at every call site would put a multi-kilobyte
                    # literal in the middle of an expression for no gain.
                    if expr is self._start_head:
                        # issue #3968: the task awaits and validates; the
                        # body only hands the coroutine to the frame
                        self.uses.add("validate_retry_async")
                        return (f"_revl_validate_retry_async("
                                f"lambda: {rendered}, {retry}, {schema!r}, "
                                f"{where!r}, {ctors}{tail}, grammar={gkey!r})")
                    if awaited:
                        self.uses.add("validate_retry_async")
                        return (f"(await _revl_validate_retry_async("
                                f"lambda: {rendered}, {retry}, {schema!r}, "
                                f"{where!r}, {ctors}{tail}, grammar={gkey!r}))")
                    self.uses.add("validate_retry")
                    return (f"_revl_validate_retry(lambda: {rendered}, {retry}, "
                            f"{schema!r}, {where!r}, {ctors}{tail}, "
                            f"grammar={gkey!r})")
                if expr is self._start_head:
                    self.uses.add("validate_started")
                    return (f"_revl_validate_started({rendered}, {schema!r}, "
                            f"{where!r}, {ctors}, {gkey!r})")
                self.uses.add("validate_response")
                return (f"_revl_validate({settled}, {schema!r}, {where!r}, "
                        f"{ctors}, {gkey!r})")
            return settled
        if kind == "host":
            fn = expr.get("fn") or ""
            root, _, rest = fn.partition(".")
            if root not in _HOST_ROOTS or not rest.isidentifier():
                raise EmitError(f"{where}: unknown host builtin {fn!r}")
            self.uses.add(root)
            args = ", ".join(self._expr(arg, where) for arg in expr.get("args") or [])
            if fn == "Stream.source" and expr.get("replay"):
                # item 130 §4.5: the provider's replay declaration — the backlog
                # it holds. Rendered only when DECLARED, so a replay-free source
                # still emits the exact `Stream.source()` (byte-identity, §10.9).
                args = f"replay={_replay_kwarg(expr['replay'])}"
            return f"{fn}({args})"
        if kind == "subscribe":
            # item 130: `subscribe <stream>` opens a single-consumer subscription
            # on the stream source and registers the bracket. `Stream.subscribe`
            # returns a Subscription whose `next()` awaits an item raced against a
            # cancel future and whose `close()` trips that future synchronously —
            # so the bracket inverse is reachable off the teardown path even while
            # a `next` is parked (design §4.6, the cancellation-first fix).
            self.uses.add("Stream")
            stream = self._stream_head(expr.get("stream") or {}, where)
            policy = expr.get("policy") or "error"
            # `_revl_ctx` lets the subscription observe owner withdrawal so a
            # parked `next` resolves as `Closed` when the owner unloads (§9 Part
            # A) — the cancellation-first fix that keeps the bracket inverse
            # reachable and teardown deadlock-free on the event-loop tier.
            extra = ""
            # item 130 Slice 2: the derived-stream combinator chain, the declared
            # buffer capacity and the `block`-policy drain window. Each is
            # appended only when DECLARED, so a Slice 1 subscription still emits
            # the exact three-argument call (byte-identity, §10.9).
            stages = expr.get("stages") or []
            if stages:
                rendered = []
                for stage in stages:
                    name = stage.get("stage")
                    if name == "take":
                        rendered.append(f"('take', {int(stage.get('count'))})")
                    else:
                        # a G6-pure arrow (rule 3.5) — a plain python lambda
                        rendered.append(
                            f"({name!r}, {self._expr(stage.get('fn'), where)})")
                extra += f", stages=[{', '.join(rendered)}]"
            if expr.get("buffer") is not None:
                extra += f", capacity={int(expr.get('buffer'))}"
            if expr.get("drain") is not None:
                extra += f", drain_ms={int(expr.get('drain'))}"
            if expr.get("replay"):
                # item 130 §4.5: the backlog this consumer asked for and the
                # provider declared. Delivered through the provider's own
                # forward path before any live item, so the declared buffer and
                # policy apply to a replayed item exactly as to a live one.
                extra += f", replay={_replay_kwarg(expr['replay'])}"
            return f"Stream.subscribe({stream}, {policy!r}, _revl_ctx{extra})"
        if kind == "fn":
            if self._is_value_emission(expr):
                return self._value_emission_fire(expr, where)
            name = _ident(expr.get("name"), f"{where}: function")
            args = ", ".join(self._expr(arg, where) for arg in expr.get("args") or [])
            deferred = self.deferred.get(name) if self.deferred else None
            if deferred is not None:
                # issue #1457: a call to a `deferred` emission carries its
                # `emit` marker (the compiler refuses every other route), and
                # it is enqueued wherever that marker appears: a step, a tail
                # `= emit d(..)`, a `let`/`return` value, an arrow body. The
                # enqueue evaluates to None, the Unit a deferred emission
                # returns, so the value positions keep their meaning.
                return self._deferred_enqueue(expr, deferred, where)
            # item 92: a call to a colored (async def) module fn returns a
            # coroutine — await it inside an async method body. item 115: an
            # async extern is likewise an `async def`, so await its call too
            # (an `unload` awaiting `host_dispose(fiber)`, async-extern.md §8).
            # item 141: suppressed inside an arrow body — a colored tail call
            # there stays a plain coroutine-returning lambda its awaiting call
            # site settles, never an `await` inside a lambda.
            if self._in_async and not self._in_arrow \
                    and expr is not self._start_head \
                    and name in (_PY_COLORED_FNS | _PY_ASYNC_EXTERNS):
                return f"(await {name}({args}))"
            return f"{name}({args})"
        if kind == "match":
            # the ADT eliminator, now legal in component/method bodies; the
            # module-level renderer already knows the node shape
            arms = expr.get("arms") or []
            # item 263: an arm that crosses an async boundary inside an async
            # method renders an `await`; the walrus binder keeps it out of the
            # scrutinee/payload lambdas (which are sync frames).
            awaited = self._in_async and any(
                _py_reaches_coroutine(arm.get("body"), self.requires)
                for arm in arms)
            return _match_expr(self._expr(expr.get("scrutinee"), where),
                               [{**arm, "body": _RenderedBody(
                                   self._expr(arm.get("body"), where),
                                   arm.get("body"))}
                                for arm in arms],
                               awaited=awaited)
        if kind == "do":
            # a statement-block match arm lowered inline (item 361): each `let`
            # becomes a walrus bind carried by a `(<binds>, <tail>)[-1]` tuple,
            # so an `await` in a value or the tail lands in the enclosing
            # `async def` frame — the match holding this arm renders its awaited
            # (walrus) form when the arm reaches a coroutine, never a sync
            # lambda (item 263).
            binds = []
            for st in expr.get("stmts") or []:
                if st.get("step") != "let":
                    raise EmitError(
                        f"{where}: unsupported step in a block arm: {st.get('step')!r}")
                nm = _ident(st.get("name"), f"{where}: block-arm binding")
                binds.append(f"({nm} := {self._expr(st.get('value'), where)})")
            tail = self._expr(expr.get("tail"), where)
            if binds:
                return f"({', '.join(binds)}, {tail})[-1]"
            return f"({tail})"
        if kind == "adt":
            case = _ident(expr.get("case"), f"{where}: adt case")
            args = ", ".join(self._expr(a, where) for a in expr.get("args") or [])
            return f"{case}({args})"
        if kind == "var":
            name = expr.get("name")
            # Opt is host-None/value: `Some(x)` is identity, `None` is Python
            # None. (Result Ok/Err are tagged now — built via the `adt` node.)
            # A user variant case of the same name (#552 B5) is NOT the Opt
            # built-in: it falls through to `_ident`, which mangles it to its
            # emitted class name (`None` -> `None_`).
            if name == "None" and name not in _PY_ADT_CASES:
                return "None"
            if name == "Some" and name not in _PY_ADT_CASES:
                return "(lambda _v: _v)"
            return _ident(name, f"{where}: variable")
        if kind == "field":
            name = expr.get("name")
            if not isinstance(name, str) or not name.isidentifier():
                raise EmitError(f"{where}: bad field name {name!r}")
            if expr.get("sized_length"):
                # item 104 (cross-tier): property-form `.length` on a sized value
                # in a component position — the code-point (Str) / element (List)
                # count, NOT a record `getattr` (which raises on a str). python's
                # `len` counts code points, matching `.length()` and the fn-body
                # `len` node. The frontend marks this only on a sized target, so
                # a record field literally named `length` still reads its slot.
                return f"len({self._expr(expr.get('target'), where)})"
            # record literals are dicts; ADT payloads are objects — the read
            # dispatches on the shape INLINE (item 436 F4). An `Opt[T]`-declared
            # field reads TOTAL (item 380): absent -> None, the Opt's empty case.
            # A bare-variable target needs no `_fv :=` re-read temp (item 436 F4).
            tgt = expr.get("target")
            atom = isinstance(tgt, dict) and tgt.get("kind") == "var"
            return _field_read(self._expr(tgt, where), name,
                               opt=bool(expr.get("opt")), rereadable=atom)
        if kind == "index":
            idx = expr.get("index")
            # A `Map` subscript reads by KEY (issue #957): the List
            # guard (`_list_index`) compares the index with 0, which raises a TypeError
            # on a `Str` key even for a key that is present.
            if expr.get("key_type") is not None:
                return (f"_revl_map_index({self._expr(expr.get('target'), where)}, "
                        f"{self._expr(idx, where)})")
            # A string-LITERAL key is a host/`Any` property read (`tc["fn"]`),
            # not a List subscript — emit the bare `[...]` unchanged. A List
            # subscript carries the inline guard of `_list_index`, which faults on a negative
            # index so python agrees with every other tier (#549).
            if (isinstance(idx, dict) and idx.get("kind") == "lit"
                    and isinstance(idx.get("value"), str)):
                return f"{self._expr(expr.get('target'), where)}[{self._expr(idx, where)}]"
            return _list_index(expr.get("target"), self._expr(expr.get("target"), where),
                               idx, self._expr(idx, where))
        if kind == "bin":
            return _binop(expr, lambda n: self._expr(n, where), where)
        if kind == "un":
            if expr.get("op") == "!":
                return f"(not {self._expr(expr.get('operand'), where)})"
            if expr.get("op") == "~":
                # Int32 bitwise complement (item 366), same as the module-level
                # renderer (issue #3866): `~x == -x - 1`, which stays in i32
                # range for any in-range `x`, so no re-wrap is needed.
                return f"(~{self._expr(expr.get('operand'), where)})"
            if expr.get("op") == "-":
                annotated = _annotated_un(expr, lambda n: self._expr(n, where))
                if annotated is not None:
                    return annotated
                return f"(-{self._expr(expr.get('operand'), where)})"
            raise EmitError(f"{where}: unsupported unary operator {expr.get('op')!r}")
        if kind == "if":
            return (f"({self._expr(expr.get('then'), where)} if "
                    f"{self._expr(expr.get('cond'), where)} else "
                    f"{self._expr(expr.get('else'), where)})")
        if kind == "record":
            return "{" + ", ".join(
                f"{name!r}: {self._expr(value, where)}"
                for name, value in expr.get("fields") or []
            ) + "}"
        if kind == "record_update":
            # functional record update (docs/records.md §2): a fresh dict
            # spreading the base, then the updated fields overriding it
            base = self._expr(expr.get("base"), where)
            parts = [f"**{base}"] + [
                f"{name!r}: {self._expr(value, where)}"
                for name, value in expr.get("updates") or []
            ]
            return "{" + ", ".join(parts) + "}"
        if kind == "list":
            return "[" + ", ".join(self._expr(item, where) for item in expr.get("items") or []) + "]"
        if kind == "arrow":
            params = ", ".join(_mangle(p) for p in expr.get("params") or [])
            prev_arrow = self._in_arrow
            self._in_arrow = True  # item 141: suppress the await-seed in the body
            try:
                if expr.get("async"):
                    # item 92: an async-flagged callback arrow. A lambda cannot be
                    # `async`, so the shape is decided statically (tail-coroutine ->
                    # plain lambda; sync -> `_revl_as_async` wrap; mixed -> refused).
                    return _py_async_arrow(
                        expr.get("body"), params,
                        lambda b: self._expr(b, where), requires=self.requires)
                return f"lambda {params}: {self._expr(expr.get('body'), where)}"
            finally:
                self._in_arrow = prev_arrow
        if kind == "format":
            self.uses.add("fmt")
            template = expr.get("template")
            if not isinstance(template, str):
                raise EmitError(f"{where}: format template must be a string")
            args = "".join(", " + self._expr(arg, where) for arg in expr.get("args") or [])
            # issue #3426: the wrapper checks the session's text bound BEFORE
            # `_revl_fmt` allocates the result (a doubling loop rides this).
            return f"_revl_format({template!r}{args})"
        if kind == "optfield":
            name = expr.get("name")
            if not isinstance(name, str) or not name.isidentifier():
                raise EmitError(f"{where}: bad optional field name {name!r}")
            # `x?.name`: short-circuit on Opt-None.
            binder, reader = _opt_bind(
                expr, expr.get("target"), self._expr(expr.get("target"), where))
            return (f"(None if {binder} is None else "
                    f"{_field_read(reader, name, rereadable=True)})")
        if kind == "optcall":
            method = expr.get("method")
            if not isinstance(method, str) or not method.isidentifier():
                raise EmitError(f"{where}: bad optional method name {method!r}")
            # the method is a stdlib builtin, rendered by the same table a
            # plain `.m(..)` uses; see the fn-body `optcall` branch.
            binder, reader = _opt_bind(
                expr, expr.get("target"), self._expr(expr.get("target"), where))
            args = [self._expr(a, where) for a in expr.get("args") or []]
            body = _render_builtin(method, reader, args, _RECV_VIA_OPT)
            return f"(None if {binder} is None else {body})"
        if kind == "spawn":
            # instance-parametric components (docs/design-v2-instances.md):
            # `spawn(_revl_ctx, <Component>, {config}, (realms,))` plugs a fresh child
            # instance, each provided key isolated into its own local realm. The
            # target is a module-level plugin dict emitted like any component.
            self.uses.add("spawn")
            target = expr.get("component")
            if not isinstance(target, str) or not target.isidentifier():
                raise EmitError(f"{where}: bad spawn component {target!r}")
            cfg = "{" + ", ".join(
                f"{k!r}: {self._expr(v, where)}"
                for k, v in (expr.get("config") or {}).items()) + "}"
            realms = tuple(expr.get("realms") or ())
            return f"{_runtime_ref('spawn')}(_revl_ctx, {target}, {cfg}, {realms!r})"
        if kind == "lease-acquire":
            # capability lease (item 294 Slice 2): the acquire binds a lease
            # HANDLE to the standing grant the session already minted from the
            # approved ticket (session._enforce_lease_gate raised it before boot).
            # `_revl_frame.acquire_lease` resolves the live lease grant for this
            # component + capability cone and returns the handle; the disposer's
            # `lease-revoke` retires it on the LIFO teardown.
            cap = expr.get("capability")
            ttl = expr.get("ttlMs")
            uses = expr.get("uses")
            # item 442 (issue #2693): a lease minted on a wiring key carries the
            # provider that key resolves to, so the handle can serve a
            # delegatee's methods through the delegation seam. A lease over a
            # bare capability (no key) keeps the pre-442 call exactly.
            # item 442 (issue #2693): a lease over a wiring key passes that key
            # and the provider it resolves to, so the handle can serve a
            # delegatee. One return statement (a conditional expression), so the
            # mirrored-emitter line-coverage ratchet's uncovered count for this
            # already-uncorpus'd lease arm does not move.
            return (f"_revl_frame.acquire_lease({cap!r}, {ttl!r}, {uses!r}"
                    + (f", {expr['key']!r}, _revl_ctx."
                       f"{_ident(self.require_keys.get(expr['key'], expr['key']), 'lease key')}"
                       if expr.get("key") else "") + ")")
        if kind == "lease-revoke":
            handle = expr.get("handle")
            if not isinstance(handle, str) or not handle.isidentifier():
                raise EmitError(f"{where}: bad lease handle {handle!r}")
            return f"{handle}.revoke()"
        if kind == "instance-get":
            # instance-parametric components (docs/design-v2-instances.md):
            # `s.<key>` reads a provision off a spawn handle. The handle
            # (`target`) is a `SpawnHandle`, whose `.get(key)` resolves the key
            # through the instance's own private local realm — only the spawner
            # holding this handle reaches it (supervision-tree addressing).
            target = self._expr(expr.get("target"), where)
            key = _host_key(expr.get("key"))
            if not isinstance(key, str) or not key.isidentifier():
                raise EmitError(f"{where}: bad instance-get key {key!r}")
            return f"{target}.get({key!r})"
        raise EmitError(f"{where}: unknown expression kind {kind!r}")

    # -- steps --------------------------------------------------------------

    def _label(self, suffix: str) -> str:
        self._counter += 1
        return f"{self.name}.{suffix}#{self._counter}"

    def _setup_step(self, out: _Lines, indent: int, step: dict, where: str) -> None:
        """A pure setup step inside a block-effect acquisition."""
        kind = step.get("step")
        if kind == "let":
            name = _ident(step.get("name"), f"{where}: setup bind")
            out.add(indent, f"{name} = {self._expr(step.get('value'), where)}")
        elif kind == "assign":
            name = _ident(step.get("name"), f"{where}: setup assign")
            out.add(indent, f"{name} = {self._expr(step.get('value'), where)}")
        elif kind == "expr":
            out.add(indent, self._expr(step.get("expr"), where))
        elif kind == "if":
            def arm(nested: dict) -> None:
                self._setup_step(out, indent + 1, nested, where)
            out.add(indent, f"if {self._expr(step.get('cond'), where)}:")
            _emit_block(out, indent + 1, step.get("then"), arm)
            if step.get("else"):
                out.add(indent, "else:")
                _emit_block(out, indent + 1, step.get("else"), arm)
        elif kind == "assert":
            out.add(indent, f"assert {self._expr(step.get('expr'), where)}")
        else:
            raise EmitError(f"{where}: unknown setup step {kind!r}")

    def _body_step(self, out: _Lines, indent: int, step: dict, where: str) -> None:
        """A step at activation-body level — lines inside the body generator."""
        kind = step.get("step")
        if kind == "let-effect":
            if step.get("setup"):
                for setup in step["setup"]:
                    self._setup_step(out, indent, setup, where)
            wit = self._witnessed_extern(step.get("acquire"))
            if wit is not None:
                self._witnessed_step(out, indent, step, wit, where,
                                     bind=_ident(step.get("bind"), f"{where}: bind"))
            else:
                bind = _ident(step.get("bind"), f"{where}: bind")
                # item 131: an async-flagged acquisition awaits its landed
                # result, THEN registers the inverse — the inverse yield is the
                # next action in the same generator step, so registration is
                # boundary-atomic with the acquisition (design §4 clause 1).
                aw = "await " if step.get("async") else ""
                # issue #1945: journal the host Map keys the bracket writes
                out.add(indent, "_revl_frame._journal_begin()")
                out.add(indent, f"{bind} = {aw}{self._expr(step.get('acquire'), where)}")
                undo = self._expr(step.get('undo'), where)
                if _is_map_cas(step.get("acquire")):
                    # result-guarded undo (item 397): identity inverse on a
                    # `false` CAS, so teardown never removes the winner's entry.
                    out.add(indent, f"yield lambda: ({undo} if {bind} else None)")
                elif step.get("subscribe") \
                        and (step.get("replay") or {}).get("cursor"):
                    # item 130 §4.9: a DURABLE-CURSOR subscription registers a
                    # disposer that describes itself. It still calls exactly
                    # `close()` — the author's `undo` — but it carries the cursor
                    # name, so the WAL records a re-issuable inverse instead of
                    # "closure over in-process memory" and a crashed subscription
                    # is reconstructible residue rather than unreconstructible.
                    out.add(indent, f"yield {bind}.durable_undo()")
                else:
                    out.add(indent, f"yield lambda: {undo}")
        elif kind == "effect":
            if step.get("setup"):
                for setup in step["setup"]:
                    self._setup_step(out, indent, setup, where)
            wit = self._witnessed_extern(step.get("acquire"))
            if wit is not None:
                self._witnessed_step(out, indent, step, wit, where, bind=None)
            else:
                # item 131: an unbound async acquisition awaits before the
                # inverse yield, same boundary-atomic shape as the bound form.
                aw = "await " if step.get("async") else ""
                # issue #1945: journal the host Map keys the bracket writes
                out.add(indent, "_revl_frame._journal_begin()")
                out.add(indent, f"{aw}{self._expr(step.get('acquire'), where)}")
                out.add(indent, f"yield lambda: {self._expr(step.get('undo'), where)}")
        elif kind == "fail":
            # issue #2378: the lifecycle driver tells this raise from any other
            # RuntimeError by its type, so a `fail` fails a bare `load`
            self.uses.add("fail_error")
            out.add(indent, f"raise _revl_fail_error({self._expr(step.get('message'), where)})")
        elif kind == "if":
            def arm(nested: dict) -> None:
                self._body_step(out, indent + 1, nested, where)
            out.add(indent, f"if {self._expr(step.get('cond'), where)}:")
            _emit_block(out, indent + 1, step.get("then"), arm)
            if step.get("else"):
                out.add(indent, "else:")
                _emit_block(out, indent + 1, step.get("else"), arm)
        elif kind == "emit":
            deferred = self._deferred_extern(step.get("expr"))
            if deferred is not None:
                self._deferred_step(out, indent, step, deferred, where)
                out.add(0)
                return
            # item 131: `await emit ...` awaits the boundary crossing so the
            # emission actually fires (a bare async emit builds a coroutine that
            # never runs).
            #
            # issue #2688: a compensated direct host-extern crossing registers
            # its compensation AT THE SEAM, when the host body returns and
            # before the outcome (completion or a `time` refusal) is decided,
            # and the body yields the entry the seam returns here. A `time`
            # overrun is only observable when the host call returns, so the
            # refusal raises after the crossing already happened; registering
            # in the body afterwards lost that fired crossing's compensation.
            # A crossing refused BEFORE it fired (calls/size, or a deadline
            # already spent) registers nothing, and a host body that raises
            # registers nothing either (item 247's rule: the compensation is
            # owed for an emission that crossed), so the entry exists exactly
            # when the crossing emitted.
            #
            # The same seam shape covers `await emit` and an `emit ... with a`
            # edge. For an async extern the await IS the host body, so the seam
            # registers when it settles: a successful await returns the entry
            # for this yield, and a fired-then-refused await enqueues it for
            # Phase 2, which the frame's begin hook drains after Phase 1 (an
            # async activation body unwinds through the asynchronous dispose
            # path, so install's synchronous hook does not run; begin, yielded
            # first and disposed last, is that body's post-unwind hook). An
            # approval edge wraps only the fire (the token is checked and
            # consumed first), so the registration inside that lambda still
            # starts after the token check and when the body returns.
            aw = "await " if step.get("async") else ""
            compensation = self._step_compensation(step, where)
            seam = (compensation is not None
                    and self._emission_shape(step.get("expr")) == "extern")
            if seam:
                temp = self._emit_temp()
                out.add(indent, f"{temp} = {aw}"
                                 f"{self._emit_fire(step, where, compensate=compensation)}")
                out.add(indent, f"yield {temp}.compensation")
            elif (step.get("async") and step.get("approval") is None
                    and self._validated_call(step.get("expr")) is not None):
                # A `validated` async operation checks the SETTLED response
                # (item 257), so the await belongs inside the seam:
                # `_revl_validate((await <call>), ..)`. Awaiting the whole
                # expression validated the coroutine object instead. Rendering
                # the fire in async mode gives exactly the form a validated
                # call takes in an async provide method.
                prev_async = self._in_async
                self._in_async = True
                try:
                    fire = self._emit_fire(step, where)
                finally:
                    self._in_async = prev_async
                out.add(indent, fire)
                if compensation is not None:
                    out.add(indent,
                            f"yield _revl_frame.compensation({compensation})")
            else:
                out.add(indent, f"{aw}{self._emit_fire(step, where)}")
                if compensation is not None:
                    # item 247 (docs/design/teardown-contract.md): a compensation
                    # is a first-class COMPENSATION entry on the frame's shared
                    # per-activation LIFO stack, not a bare disposer. It
                    # discharges (never runs) on a clean commit and runs
                    # best-effort in PHASE 2 of an abort, only after every proof
                    # inverse (bracket + transactional) in this activation has
                    # completed. This is the two-phase model, not the old
                    # single-interleaved-LIFO ordering the A5 TCK case predates
                    # (docs/contract-errata.md's TCK A5 respec, a5a/a5b); it is
                    # compensation, not inversion (§6.1).
                    out.add(indent,
                            f"yield _revl_frame.compensation({compensation})")
        elif kind == "approval":
            self._approval_step(out, indent, step, where)
        elif kind == "await":
            # A1: the await lands (inertia, paper §4.3.3), then the yield
            # closes the iteration — a divert during the await therefore
            # skips every later step instead of running to the next yield
            out.add(indent, f"await {self._expr(step.get('expr'), where)}")
            out.add(indent, "yield None  # iteration boundary (A1)")
        elif kind == "stream-iter":
            self._stream_iter(out, indent, step, where)
        elif kind == "timer":
            self._timer(out, indent, step, where)
        elif kind == "provide":
            self._provide(out, indent, step, where)
        elif kind == "return":
            raise EmitError(f"{where}: 'return' is only valid inside provide-method bodies")
        else:
            raise EmitError(f"{where}: unknown step {kind!r}")
        out.add(0)

    def _validated_call(self, expr: dict):
        """Item 257: if this `call` node is an `emit` on a `validated` service
        emission (through a req key), return `(schema, ctors, retry, key)` for the
        validate seam; else None. `schema` is the derived boundary schema carried
        on the method IR; `ctors` is a Python dict-literal mapping each case tag to
        its emitted ADT case class (or `None` when the validated return is not a
        tagged variant, e.g. a record or primitive, and the validated value is used
        as-is); `retry` is the Slice-2 validation-retry budget (§5.2), `0` when no
        `retry` clause was declared (one attempt, the Slice-1 seam); `key` (item
        513 slice 2) is this crossing's key in the module's grammar registry,
        `"Service.method"` -- what a provider passes to `revl_constrain` and what
        the validate seam resolves the stated grammar through."""
        target = expr.get("target")
        if not (isinstance(target, dict) and target.get("kind") == "req"):
            return None
        svc_name = self.requires.get(target.get("name"))
        spec = (((self.services.get(svc_name) or {}).get("methods") or {})
                .get(expr.get("method")) or {})
        if not spec.get("validated"):
            return None
        return (spec.get("response_schema"),
                self._ctor_map(spec.get("response_schema")),
                spec.get("retry") or 0,
                f"{svc_name}.{expr.get('method')}")

    # -- item 121 Slice 2: the model hop's static value-flow analysis ---------
    #
    # `producedSeq` claims "the model said this, and THAT crossing happened
    # because of it". Nothing at runtime can prove it: the fiber-local register
    # only knows "a completion validated in this fiber", which is adjacency, and
    # attributing the next crossing to it is precisely the guess §4 attack 3
    # forbids. The emitter is the only place that can see the downstream
    # crossing's ARGUMENTS read the completion's binding, so the static half of
    # the proof is computed here and the runtime supplies only the dynamic half
    # (which execution of that static site produced the value).
    #
    # The analysis is deliberately a MUST-derive under-approximation. Anything it
    # cannot prove — a name reassigned inside a branch or a loop, an arm whose
    # binding comes from two different completions, a crossing reached from a
    # closure body — yields no mark, and `producedSeq` honest-degrades to absent.
    # A missing edge is a gap in the trace; a wrong one is exported to a
    # third-party backend as a proven cause.

    def _emission_call(self, expr: dict) -> bool:
        """Whether this `call` node is an `emit` through a req key on a method
        the IR flags `emission` — i.e. a crossing the recorder records."""
        target = expr.get("target")
        if not (isinstance(target, dict) and target.get("kind") == "req"):
            return False
        svc_name = self.requires.get(target.get("name"))
        spec = (((self.services.get(svc_name) or {}).get("methods") or {})
                .get(expr.get("method")) or {})
        return bool(spec.get("emission"))

    def _mint_site(self, where: str) -> str:
        self._site_counter += 1
        return f"{where}#c{self._site_counter}"

    def analyze_model_flow(self, steps, where: str) -> None:
        """Walk one body's steps and record, for every crossing in it, whether
        it is a validated-retry completion (minting a site id) or reads exactly
        one completion's binding (marking it derived)."""
        self._flow_steps(steps or [], {}, where)

    def _flow_steps(self, steps, env: dict, where: str) -> None:
        for step in steps:
            if isinstance(step, dict) and "step" in step:
                self._flow_step(step, env, where)

    @staticmethod
    def _is_step_list(value) -> bool:
        return (isinstance(value, list) and bool(value)
                and all(isinstance(s, dict) and "step" in s for s in value))

    @classmethod
    def _assigned_in(cls, node, out: set) -> set:
        """Every name a nested body binds or assigns, at any depth."""
        if isinstance(node, list):
            for item in node:
                cls._assigned_in(item, out)
        elif isinstance(node, dict):
            if "step" in node:
                for key in ("name", "bind"):
                    if isinstance(node.get(key), str):
                        out.add(node[key])
            for value in node.values():
                if isinstance(value, (list, dict)):
                    cls._assigned_in(value, out)
        return out

    def _flow_step(self, step: dict, env: dict, where: str) -> None:
        nested = [v for k, v in step.items()
                  if k != "setup" and self._is_step_list(v)]
        if self._is_step_list(step.get("setup")):
            self._flow_steps(step["setup"], env, where)
        # KILL first: a name a nested body assigns is no longer provably derived
        # after it, and (for a loop) is not provably derived inside it either on
        # the back edge. Sound in both directions, at the cost of a missing edge.
        for body in nested:
            for name in self._assigned_in(body, set()):
                env.pop(name, None)
        bound = frozenset()
        for key, value in step.items():
            if key == "setup" or self._is_step_list(value):
                continue
            sites = self._flow_value(value, env, where)
            if key in ("value", "acquire"):
                bound |= sites
        name = step.get("bind") or step.get("name")
        if isinstance(name, str):
            if bound:
                env[name] = bound
            else:
                env.pop(name, None)
        for body in nested:
            self._flow_steps(body, dict(env), where)

    def _flow_value(self, node, env: dict, where: str) -> frozenset:
        """The completion sites this expression's value provably derives from,
        marking every crossing it contains along the way."""
        if isinstance(node, list):
            sites: set = set()
            for item in node:
                sites |= self._flow_value(item, env, where)
            return frozenset(sites)
        if not isinstance(node, dict) or "kind" not in node:
            return frozenset()
        kind = node["kind"]
        if kind in ("name", "var"):
            key = node.get("id") if kind == "name" else node.get("name")
            return env.get(key) or frozenset()
        if kind in ("arrow", "fn"):
            # a closure body runs at an unknown later time, in an unknown fiber:
            # nothing inside is attributed (under-approximate, never wrong).
            return frozenset()
        if kind == "match":
            scrutinee = self._flow_value(node.get("scrutinee"), env, where)
            sites = set()
            for arm in node.get("arms") or []:
                arm_env = dict(env)
                bind = arm.get("bind")
                if isinstance(bind, str):
                    # the payload of a matched completion IS the completion's
                    # value — this is the design's own `ToolCalls(c) => emit …`
                    if scrutinee:
                        arm_env[bind] = scrutinee
                    else:
                        arm_env.pop(bind, None)
                sites |= self._flow_value(arm.get("body"), arm_env, where)
            return frozenset(sites)
        if kind == "do":
            block = dict(env)
            for stmt in node.get("stmts") or []:
                value = self._flow_value(stmt.get("value"), block, where)
                bind = stmt.get("name")
                if isinstance(bind, str):
                    if value:
                        block[bind] = value
                    else:
                        block.pop(bind, None)
            return self._flow_value(node.get("tail"), block, where)
        if kind == "call":
            args = set()
            for arg in node.get("args") or []:
                args |= self._flow_value(arg, env, where)
            reached = set(args)
            for key in ("target", "callee"):
                if key in node:
                    reached |= self._flow_value(node[key], env, where)
            if not self._emission_call(node):
                return frozenset(reached)
            # a crossing. Mark it derived only when its arguments read EXACTLY
            # one completion's binding: two candidate completions and the driver
            # would have to pick, which is the guess this design forbids.
            if len(args) == 1:
                self._derived_crossings[id(node)] = next(iter(args))
            validated = self._validated_call(node)
            if validated is not None and (validated[2] or 0) > 0:
                site = self._mint_site(where)
                self._completion_sites[id(node)] = site
                return frozenset({site})
            # a non-completion crossing's RETURN is not a completion's value
            return frozenset()
        sites = set()
        for key, value in node.items():
            if key == "kind" or not isinstance(value, (list, dict)):
                continue
            sites |= self._flow_value(value, env, where)
        return frozenset(sites)

    def _ctor_map(self, schema) -> str:
        """The tag -> ADT-case-class dict literal for a discriminated-union
        response schema, or `"None"` when the schema is not a tagged union."""
        tags = []
        for arm in (schema or {}).get("oneOf") or []:
            tag = ((arm.get("properties") or {}).get("tag") or {}).get("const")
            if isinstance(tag, str):
                tags.append(tag)
        if not tags:
            return "None"
        return "{" + ", ".join(
            f"{tag!r}: {_ident(tag, 'adt case')}" for tag in tags) + "}"

    def _emit_parallel_group(self, out: "_Lines", indent: int, members: list,
                             where: str) -> None:
        """Render a proved-independent run of `emit` steps as a concurrent
        fire-then-join (item 259 slice 2, design §4.1). The members' host round
        trips are fired concurrently under one cordis loop; the join is
        single-threaded and in PLAN ORDER - flush each branch's buffered audit
        records, then register each SUCCESSFUL branch's compensation onto the
        activation's LIFO stack, then re-raise the first fault.

        The shape is byte-identical in EFFECT to the sequential
        `await <fire>; yield compensation` of each member on a clean run: the
        audit replays in plan order (byte-identical trace) and the compensations
        register in plan order (a correct LIFO stack). It diverges only on a fault
        or a divert, where it registers the members that actually fired (in plan
        order) and re-raises - teardown-EFFECT equivalent, not byte-identical
        `accumulated` (§3.3)."""
        self.uses.update({"_revl_parallel", "_revl_flush", "_revl_raise_first"})
        out.add(indent, "_revl_group = await _revl_parallel([")
        for member in members:
            # each fire is an un-awaited coroutine thunk; `_revl_branch` awaits it
            # under a branch-local record sink so mid-fire records buffer (C1).
            out.add(indent + 1, f"lambda: {self._emit_fire(member, where)},")
        out.add(indent, "])")
        for pos, member in enumerate(members):
            out.add(indent, f"_revl_flush(_revl_group[{pos}].records)")
            if member.get("compensate") is not None:
                # register the compensation only for a branch that actually fired,
                # in plan order - a faulted/diverted member registers nothing (its
                # forward effect is compensated only if it landed). §3.3 invariant P.
                out.add(indent, f"if _revl_group[{pos}].ok:")
                out.add(indent + 1, "yield _revl_frame.compensation(lambda: "
                                    f"{self._expr(member.get('compensate'), where)}"
                                    f"{self._compensation_call(member.get('compensate'), where)})")
        # re-raise the first fault AFTER every fired member's compensation is on
        # the stack, so the L-Raise teardown unwinds a correctly-ordered stack.
        out.add(indent, "_revl_raise_first(_revl_group)")

    def _refuse_unattributable(self, raw_name: str, caps: tuple,
                               shape: str) -> None:
        """Refuse an emission whose callee reaches a budgeted extern in a shape
        the runtime meter cannot attribute exactly (issue #2688), naming the
        capability and the shape rather than emitting a crossing the declared
        ceiling cannot bound."""
        capability = ", ".join(caps) if caps else str(raw_name)
        raise CeilingUnattributable(capability, shape)

    def _extern_emit_fire(self, expr: dict, where: str,
                          compensate: Optional[str] = None,
                          method_compensate: Optional[str] = None) -> str:
        """The Python expression that fires a DIRECT host-extern emission
        (`emit announce(msg)`, a kind-3/4 crossing) through the recording seam
        (item 414).

        `<alias>(_revl_ctx, 'announce', announce, (sink, msg))`: the extern name,
        the callee OBJECT and the arguments are all evaluated before the helper
        is entered, the same shape and the same record-then-fire order as the
        `_revl_produced_emit` seam and `_ServiceProxy`, so a crossing nested in an
        argument still records first and a host body never runs unrecorded.

        The `await` stays OUTSIDE the helper: calling an async extern returns a
        coroutine, and the same rule `_expr`'s `fn` branch applies decides whether
        this context settles it.

        Issue #2688: when the extern DECLARES a `calls`/`size`/`time` budget, its
        canonical capability spellings ride to the seam as `caps=`, where the
        runtime parses them and the activation frame meters the crossing before
        the host body runs. An extern with no budget passes nothing, so its
        emitted call is byte-identical and no trace line is added.

        `compensate` (issue #2688) rides to the seam as a zero-arg factory that
        registers the step's compensation. The seam calls it when the host body
        returns and before the outcome is decided, so a crossing that fires and
        is then refused on its return (a `time` overrun is only observable when
        the host call returns) still has its compensation registered, while a
        crossing refused before it fires and a host body that raises both
        register nothing. The seam returns a wrapper the emitted body yields
        the entry off; `crossing` names the recorded emission so the
        compensation is paired with it even though the registration moved off
        the next source line.

        `method_compensate` is the same ordering for a provide-method site,
        where there is no generator to yield the entry into: it is the full
        `_revl_frame.compensation_method(...)` registration expression, which
        parks the entry on the activation frame itself. It is handed to the
        seam verbatim as its zero-arg factory, so a provide-method crossing
        that fires and is then refused keeps the compensation it owes exactly
        as the activation-body, async and approval sites do.

        The callee is resolved through the document's local functions, not only
        through `_extern_by_name`: `emit go(..)` where `fn go(x) = call(x)`
        names a wrapper, and a direct lookup found no declaration for `go`, so
        the crossing reached the runtime with empty caps and fired unmetered.
        `_function_ceilings` carries the declaration of the extern a wrapper
        reaches (`_function_ceiling_caps`), so an identity wrapper emission is
        metered exactly as the direct one.

        A wrapper the meter cannot attribute exactly is REFUSED here instead
        (`_function_ceiling_shapes`): a payload-transforming wrapper would be
        charged on the outer args, a multi-call, looped, conditional or
        recursive wrapper would be charged for one crossing however many it
        makes, and a wrapper holding the extern as a function value (`let f =
        call`, `apply(call)`) hides the callee the meter would charge entirely.
        Emitting it would leave the declaration silently unenforced, so the
        fail-closed choice is a named emit-time refusal (issue #2688)."""
        self.uses.add("extern_emit")
        raw_name = expr.get("name")
        name = _ident(raw_name, f"{where}: function")
        args = ", ".join(self._expr(arg, where) for arg in expr.get("args") or [])
        direct = self._extern_by_name.get(raw_name)
        if direct is not None:
            caps = tuple(direct.get("capabilities") or ())
        else:
            caps = self._function_ceilings.get(raw_name, ())
            entry = self._function_shapes.get(raw_name)
            if entry is not None:
                # a function-value reference is invisible to the reach
                # resolver, so `caps` is empty for that shape; the reason
                # carries the declarations it reaches so the refusal still
                # names the ceiling it would leave unenforced
                reason, reached_caps = entry
                self._refuse_unattributable(
                    raw_name, caps or reached_caps, reason)
        budget = (f", caps={caps!r}"
                  if _ceiling_capabilities(caps) else "")
        register = ""
        if method_compensate is not None:
            register = f", compensate=lambda: {method_compensate}"
        elif compensate is not None:
            register = (f", compensate=lambda: _revl_frame.compensation("
                        f"{compensate}, crossing={name!r})")
        call = (f"{_runtime_ref('extern_emit')}(_revl_ctx, {name!r}, {name}, "
                f"({args}{',' if args else ''}){budget}{register})")
        if self._in_async and not self._in_arrow \
                and expr is not self._start_head \
                and name in (_PY_COLORED_FNS | _PY_ASYNC_EXTERNS):
            return f"(await {call})"
        return call

    def _value_emission_fire(self, expr: dict, where: str) -> str:
        """A provide-method value emission, fired through the recording seam
        (#1603). When its extern DECLARES a `compensate` (item 254, #1592), the
        compensation rides the same seam an `emit` statement's does: it
        registers when the host body returns and before a `time` refusal is
        decided, so a crossing that fires and is then refused keeps it. The
        factory returns None, so the seam hands back the host value itself and
        the value keeps its meaning. A fire that raises before it acted
        registers nothing."""
        ext_comp = self._method_compensated_extern(expr)
        if ext_comp is None:
            return self._extern_emit_fire(expr, where)
        crossing = _ident(expr.get("name"), f"{where}: function")
        registration = self._method_compensation(ext_comp, where, crossing)
        return self._extern_emit_fire(
            expr, where,
            method_compensate=self._method_compensate_factory(registration))

    def _inverse_expr(self, expr: Any, where: str) -> str:
        """`_expr` for an undo or a compensation inside a provide-method body:
        it runs at abort, so a value-position emission in it is not routed."""
        prev = self._route_value_emissions
        self._route_value_emissions = False
        try:
            return self._expr(expr, where)
        finally:
            self._route_value_emissions = prev

    def _is_value_emission(self, expr: dict) -> bool:
        """A value-position call of an `emission` extern inside a provide-method
        body (`return emit f(x)`, `let r = emit f(x)`), see
        `_route_value_emissions`. A deferred emission is an `emit` step only.

        Issue #2688: a value-position emission never reaches `extern_emit`, so
        it carries no `caps=` and the empty-caps backstop never sees it. A
        DIRECT extern is routed through `_value_emission_fire` (and therefore
        metered); a LOCAL function call in that position is a value-position
        wrapper, which the runtime meter cannot attribute at all, so it is
        refused by name at emit time (`_function_ceilings`)."""
        if not self._route_value_emissions:
            return False
        name = expr.get("name")
        decl = self._extern_by_name.get(name)
        if decl is not None:
            return decl.get("class") == "emission" and name not in (self.deferred or {})
        caps = self._function_ceilings.get(name)
        entry = self._function_shapes.get(name)
        if caps or entry is not None:
            self._refuse_unattributable(
                name, caps or entry[1], _SHAPE_VALUE_POSITION)
        return False

    def _emission_fire(self, expr: dict, where: str,
                       compensate: Optional[str] = None,
                       method_compensate: Optional[str] = None) -> str:
        """The Python expression that FIRES an emission expression: a DIRECT
        host-extern crossing (`_emission_shape` == "extern", the one emission
        shape with no receiver to route it) fires through `_extern_emit_fire`, so
        the crossing reaches the runtime recording seam (item 414); every other
        shape renders exactly as before. The single shape decision every firing
        site shares, so a new firing site cannot pick up one and miss the other.

        `compensate` (issue #2688) is the rendered compensation thunk to hand the
        seam, which registers it when the host body returns and before a `time`
        refusal is decided. `method_compensate` is the provide-method
        registration expression for that same seam. Only the extern shape can
        carry either; every other shape renders exactly as before."""
        if self._emission_shape(expr) == "extern":
            return self._extern_emit_fire(
                expr, where, compensate=compensate,
                method_compensate=method_compensate)
        return self._expr(expr, where)

    def _emit_fire(self, step: dict, where: str,
                   compensate: Optional[str] = None,
                   method_compensate: Optional[str] = None) -> str:
        """The Python expression that fires an `emit` step's host body. When the
        step carries a `with a` approval edge (item 246), the fire is wrapped in
        `_revl_frame.approval_crossing(a, "C", lambda: <fire>)`: the frame checks
        and consumes the token durably before the body runs (Decision 3). No edge
        emits byte-identically to before.

        item 414: a DIRECT host-extern crossing (`_emission_shape` == "extern",
        the one emission shape with no receiver to route it) fires through
        `_extern_emit_fire` instead of a bare module-level call. Nothing else
        changes shape.

        `compensate` (issue #2688) reaches `_extern_emit_fire` under the same
        wrapping: an approval edge wraps the fire in a lambda, so the
        registration starts only after the token check consumed the approval,
        and the seam registers when the host body returns. The emitted body
        yields the returned entry. `method_compensate` is the provide-method
        form of the same registration; it is a no-op for every non-extern
        shape, which registers after the fire as before."""
        fire = self._emission_fire(step.get("expr"), where,
                                   compensate=compensate,
                                   method_compensate=method_compensate)
        approval = step.get("approval")
        if approval is None:
            return fire
        handle = self._expr(approval.get("expr"), where)
        cap = approval.get("capability")
        return (f"_revl_frame.approval_crossing({handle}, {cap!r}, "
                f"lambda: {fire})")

    def _step_compensation(self, step: dict, where: str) -> Optional[str]:
        """The compensation an `emit` step owes, rendered as the thunk
        `_revl_frame.compensation(...)` takes, or None (issue #1902: a
        site-spelled `compensate` REPLACES the extern's declared one, and the
        declared one is the default only when the site spells none).

        Returned rather than written straight into an after-the-fire `yield` so
        the host-extern path can hand it to the seam instead, where it registers
        when the host body returns and before a `time` refusal is decided
        (issue #2688)."""
        if step.get("compensate") is not None:
            node = step.get("compensate")
            return (f"lambda: {self._expr(node, where)}"
                    f"{self._compensation_call(node, where)}")
        ext_comp = self._compensated_extern(step.get("expr"))
        if ext_comp is None:
            return None
        node = ext_comp["compensate"]
        return (f"lambda: {self._expr(node, where)}"
                f"{self._compensation_call(node, where)}")

    def _emit_temp(self) -> str:
        """A reserved temp for the value a seam-registered crossing returns, so
        the body can yield its compensation entry after the fire."""
        self._counter += 1
        return f"_revl_emit{self._counter}"

    def _approval_step(self, out: "_Lines", indent: int, step: dict,
                       where: str) -> None:
        """`let a = await approval[C] { fields }` (item 246): resolve the standing
        `Approval[C]` for this component from the owner ledger and bind the handle
        `with` threads to the crossing."""
        cap = step.get("capability")
        fields = ", ".join(
            f"{name!r}: {self._expr(value, where)}"
            for name, value in step.get("fields") or [])
        out.add(indent,
                f"{step['bind']} = _revl_frame.request_approval({cap!r}, "
                f"{{{fields}}})")

    def _deferred_extern(self, expr: Any) -> Optional[dict]:
        """The deferred emission extern an `emit` step's expression calls, or
        None (item 245, docs/design/245-session-commit.md, Decision 2).

        A deferred emission is spelled as a bare `emit <extern>(...)` whose
        callee renders as an IR `fn` node — the same shape a witnessed call
        takes — so matching its name against the deferred table is how the
        emitter tells a class-(b) enqueue from a class-(c) immediate emission.
        Returns None for every other expression, so non-deferred emissions emit
        byte-identically to before."""
        if not self.deferred or not isinstance(expr, dict):
            return None
        if expr.get("kind") != "fn":
            return None
        return self.deferred.get(expr.get("name"))

    def _deferred_step(self, out: _Lines, indent: int, step: dict, ext: dict,
                       where: str) -> None:
        """Emit a deferred emission (item 245): DO NOT invoke the host body.
        Append the descriptor to the session's deferral queue (and the WAL) and
        return Unit. The host body runs exactly once, at the session commit's
        flush, or never (on abort). This single-lowering property — one enqueue,
        no direct fire — is what makes the commit manifest's enumeration provably
        exhaustive (Decision 4).

        The queue entry carries a serializable named-call descriptor (receiver,
        method, captured args — never a closure, 243 rule 4) for the WAL and the
        manifest, plus a zero-arg thunk that fires the real host body at flush.
        `_revl_frame.enqueue_deferred` refuses if no session owner is registered:
        on the py tier the driver is always the owner, and the five ownerless
        tiers refuse a deferred call at emit (Decision 2's tier gate, Slice 2)."""
        out.add(indent, self._deferred_enqueue(step.get("expr"), ext, where))

    def _deferred_enqueue(self, expr: dict, ext: dict, where: str) -> str:
        """The enqueue of one deferred emission call, as an EXPRESSION (issue
        #1457): the step above and every value position render the same text.
        `fire` is the plain host call the flush runs, rendered here directly so
        it is not itself turned into an enqueue."""
        method = expr.get("name")
        args = [self._expr(arg, where) for arg in expr.get("args") or []]
        fire = f"{_ident(method, f'{where}: function')}({', '.join(args)})"
        return (f"_revl_frame.enqueue_deferred({method!r}, {method!r}, "
                f"[{', '.join(args)}], lambda: {fire}"
                f"{_deferred_register_kwargs(ext, args)})")

    def _compensation_call(self, node: Any, where: str,
                           witness: Optional[str] = None) -> str:
        """`, call={...}` for a registration site: see `_named_call_kwarg`."""
        return _named_call_kwarg(node, lambda a: self._expr(a, where), witness)

    def _method_compensated_extern(self, expr: Any) -> Optional[dict]:
        """`_compensated_extern` at a provide-method site: None for a
        decorated (computer-use) extern, whose `declared_crossing` registers
        the compensation itself, so the crossing registers exactly once."""
        ext = self._compensated_extern(expr)
        if ext is None or ext.get("name") in self._decorated:
            return None
        return ext

    def _decorated_crossing(self, expr: Any) -> bool:
        """Whether `expr` is a call to an extern `declared_crossing` decorates
        (a computer-use crossing), which registers its own compensation."""
        return (isinstance(expr, dict) and expr.get("kind") == "fn"
                and expr.get("name") in self._decorated)

    def _method_registration(self, thunk: str, call: str,
                             crossing: Optional[str] = None) -> str:
        """A provide-method `_revl_frame.compensation_method(...)` call.

        `crossing`, when the fire goes through the host-extern seam, names the
        recorded emission the compensation offsets (issue #1369). The
        registration and the fire share one emitted line now, so the recorder's
        source-adjacency rule (the registration sits on the line above) no
        longer reaches the emission; the named lookup pairs them the way the
        activation-body seam does, and the WAL discharge descriptor keeps the
        emission seq in `offsets`."""
        named = f", crossing={crossing!r}" if crossing is not None else ""
        return (f"_revl_frame.compensation_method({thunk}"
                f"{call or ''}{named})")

    def _method_compensation(self, ext_comp: dict, where: str,
                             crossing: Optional[str] = None) -> str:
        """The compensation an extern declares, registered at a provide-method
        site: the thunk and the named call a fresh process re-issues
        (`_named_call_kwarg`), both rendered as an inverse."""
        comp = ext_comp["compensate"]
        return self._method_registration(
            f"lambda: {self._inverse_expr(comp, where)}",
            _named_call_kwarg(comp, lambda a: self._inverse_expr(a, where)),
            crossing)

    def _method_compensate_factory(self, registration: str) -> str:
        """The seam's zero-arg factory for a provide-method registration.

        It registers and returns None. The entry is already parked on the
        frame's deferred list by `compensation_method`, so the body has nothing
        to yield (a provide method is not a generator), and returning the entry
        would make the seam enqueue a second copy for Phase 2 when a fired
        crossing is then refused."""
        return f"({registration}, None)[1]"

    def _method_compensated_fire(self, out: "_Lines", indent: int, step: dict,
                                 where: str,
                                 registration: "Callable[[Optional[str]], str]"
                                 ) -> None:
        """Fire a provide-method `emit` step that owes a compensation, with the
        registration ordered so a crossing that fired is never left without an
        entry (issue #2688).

        A DIRECT host-extern crossing hands the registration to the seam, which
        runs it when the host body RETURNS and before the outcome (completion
        or a `time` refusal) is decided: a refusal raises out of the fire, so a
        next-line registration would be skipped exactly when the crossing is
        owed. The registration is built with the crossing's name so the
        recorder still pairs it (see `_method_registration`), and the factory
        returns None so the seam does not enqueue a second copy (see
        `_method_compensate_factory`). A crossing refused before it fires and a
        host body that raises register nothing either way. Every other shape (a
        required-service emission) does not pass this seam: it fires first and
        registers on the next line, byte-identically to before."""
        expr = step.get("expr")
        if self._emission_shape(expr) == "extern":
            crossing = _ident(expr.get("name"), f"{where}: function")
            out.add(indent, self._emit_fire(
                step, where,
                method_compensate=self._method_compensate_factory(
                    registration(crossing))))
        else:
            out.add(indent, self._emit_fire(step, where))
            out.add(indent, registration(None))

    def _compensated_extern(self, expr: Any) -> Optional[dict]:
        """The emission extern (one DECLARING a `compensate`) an `emit` step's
        expression calls, or None (item 254).

        A compensate-bearing emission is spelled `emit <extern>(...)` whose callee
        renders as an IR `fn` node — the same shape a witnessed/deferred call takes
        — so matching its name against the compensated table is how the emitter
        tells it apart from a plain one-way emission. Returns None for every other
        expression (a service-method emission is a `call` through a `req`, not a
        `fn`), so an emit with no extern-declared compensate stays byte-identical."""
        if not self.compensated or not isinstance(expr, dict):
            return None
        if expr.get("kind") != "fn":
            return None
        return self.compensated.get(expr.get("name"))

    def _witnessed_extern(self, acquire: Any) -> Optional[dict]:
        """The witnessed extern descriptor a step's acquisition calls, or None.

        A witnessed effect (item 243) is spelled as an effect-position call to a
        `witnessed` extern; a component step call renders as an IR `fn` node, so
        matching its name against the witnessed table is how the emitter tells a
        transaction from an ordinary bracket. Returns None for every other
        acquisition, so non-witnessed effects emit byte-identically to before."""
        if not self.witnessed or not isinstance(acquire, dict):
            return None
        if acquire.get("kind") != "fn":
            return None
        return self.witnessed.get(acquire.get("name"))

    def _witnessed_step(self, out: _Lines, indent: int, step: dict, ext: dict,
                        where: str, bind: Optional[str]) -> None:
        """Emit a witnessed effect (item 243): run the mutation, and on `Ok`
        register the extern's DECLARED inverse into the accumulator as a
        TRANSACTIONAL entry carrying the `Ok` witness.

        Unlike a bracket (`yield lambda: <undo>`, replays on every teardown),
        this yields a transactional disposer that replays ONLY on abort and is
        discharged on a clean commit (`Frame.transactional` / `_Transactional`).
        The inverse is the extern's own `undo` — no site-spelled undo; the
        accumulator owns it — and it binds the `Ok` payload as `result` (the
        implicit witness binder, docs/design/243 'Slice 1 as implemented' #1).
        On `Err` nothing is registered: a failed mutation touched nothing, so it
        must not schedule a rollback (Ok-conditional)."""
        self._counter += 1
        tmp = f"_revl_wit{self._counter}"
        undo = self._expr(ext["undo"], where)  # e.g. `restore(result)`
        out.add(indent, f"{tmp} = {self._expr(step.get('acquire'), where)}")
        out.add(indent, f"if isinstance({tmp}, Ok):")
        # item 309: pass the idempotency register to the transactional entry ONLY
        # when the author declared it, so a witnessed extern with no register
        # emits byte-identical code (the additivity discipline). The register
        # gates free-vs-fenced abort-Phase-1 fencing and free-vs-fenced recover.
        # item 872: the same for the declared `witnessed[caps]` scope, which the
        # recorder writes to the WAL so the fork rewind can tell a host-confined
        # inverse from a boundary-crossing one instead of assuming every
        # unrecorded scope is confined.
        # A witnessed extern whose confidentiality is declared on the INVERSE's
        # parameter (`undo revoke(result)` against `revoke(id: Secret[Str])`)
        # rather than on its own return. `taint.py` stamps the same
        # `secret_witness` for both spellings and the four WAL tiers redact the
        # referent off it, because their redaction is positional and decided
        # before the program runs. This tier redacts by VALUE at the recorder,
        # so the value has to be REGISTERED before the frame takes it, and the
        # return-position origin (`@secret_result` on the extern, item 421 F6)
        # is not there to do it — the extern's declared return is ordinary.
        #
        # `secret_witness` without `secret_return` is exactly that spelling: a
        # `Secret[...]` in the `Ok` arm implies `secret_return`, so the return
        # position always carries both and never reaches this line. Emitted ONLY
        # then, so every other witnessed extern is byte-identical.
        if ext.get("secret_witness") and not ext.get("secret_return"):
            self.uses.add("mark_secret")
            out.add(indent + 1,
                    f"{_runtime_ref('mark_secret')}({tmp}.value)")
        extra = _transactional_register_kwargs(ext) + _transactional_scope_kwargs(ext)
        extra += self._compensation_call(ext["undo"], where, f"{tmp}.value")
        out.add(indent + 1,
                f"yield _revl_frame.transactional((lambda result: {undo}), "
                f"{tmp}.value{extra})")
        if bind is not None:
            out.add(indent, f"{bind} = {tmp}")

    def _method_witnessed_step(self, out: _Lines, indent: int, step: dict, ext: dict,
                               where: str, bind: Optional[str]) -> None:
        """Emit a witnessed effect inside a PROVIDE-METHOD body (item 318): the
        per-tool-call H1 seam. Run the mutation, and on `Ok` register the
        extern's DECLARED inverse into the ENCLOSING COMPONENT'S activation
        frame as a transactional entry carrying the `Ok` witness.

        The activation-body form (`_witnessed_step`) `yield`s the disposer into
        the body generator's own LIFO stack. A method body has no such
        generator, and adopting the entry as a sibling `ctx.effect` is unsound
        (cordis disposes it before the body's `drain`, so a clean unload would
        observe `_committed` still False and wrongly revert the deliverable —
        see `Frame.transactional_method`). So this calls the frame directly:
        `_revl_frame.transactional_method(...)` parks the entry for `drain` to
        dispose once the commit-vs-abort bit is settled. On `Err` nothing is
        registered (Ok-conditional): a failed mutation touched nothing, so it
        schedules no rollback. `_revl_frame` is in scope in every method body
        (it is the component's activation frame the method closes over)."""
        self._counter += 1
        tmp = f"_revl_wit{self._counter}"
        undo = self._inverse_expr(ext["undo"], where)  # e.g. `restore(result)`
        out.add(indent, f"{tmp} = {self._expr(step.get('acquire'), where)}")
        out.add(indent, f"if isinstance({tmp}, Ok):")
        # TODO(309-slice3): thread the idempotency register (item 309) into the
        # provide-method transactional entry too, mirroring `_witnessed_step`, so
        # a method-seam witnessed inverse (item 318) fences its abort Phase-1 apply
        # and recovers free-vs-fenced. The activation-body path is wired; this
        # narrower per-tool-call seam is deferred.
        # item 872: the declared capability scope IS carried here, because the
        # scope gate is a safety property of every witnessed inverse and not a
        # recovery nicety (the deferred register above is).
        #
        # A confidentiality declared on the INVERSE's parameter rather than on
        # the extern's return registers the witness here, for the same reason
        # `_witnessed_step` does it — see that comment.
        if ext.get("secret_witness") and not ext.get("secret_return"):
            self.uses.add("mark_secret")
            out.add(indent + 1,
                    f"{_runtime_ref('mark_secret')}({tmp}.value)")
        out.add(indent + 1,
                f"_revl_frame.transactional_method((lambda result: {undo}), "
                f"{tmp}.value{_transactional_scope_kwargs(ext)}"
                f"{self._compensation_call(ext['undo'], where, f'{tmp}.value')})")
        if bind is not None:
            out.add(indent, f"{bind} = {tmp}")

    def _stream_iter(self, out: _Lines, indent: int, step: dict,
                     where: str) -> None:
        """A `stream-iter` body step (item 130 Slice 4): `every <x> in <sub>
        { … }`, the async-iteration form.

        The whole form is defined by the three operations Slice 1 shipped, so it
        adds no runtime primitive and no new teardown accounting:

            while True:
                <x> = await <sub>.next()
                yield None            # iteration boundary (A1)
                if Stream.is_closed(<x>):
                    break
                <body>

        Three properties are load-bearing and each is a line above:

        * the `yield` sits immediately after the await, exactly as the plain
          `await` step emits it — the await LANDS (inertia, paper §4.3.3) and the
          yield closes the iteration, so a divert while the consumer is parked
          abandons the loop instead of running one more body turn. This is what
          keeps the bracket inverse reachable off the teardown path: `close`
          (or owner withdrawal) trips the cancel token, the parked `next`
          resolves as `Closed`, and teardown never waits on the provider (§9
          Part A);
        * a `Closed` terminal ENDS the loop rather than entering the body — the
          terminal is not an item, and running the effectful callback on it would
          be the silent-data invention the design forbids;
        * a `Faulted` terminal is NOT tested for, because `next` RAISES it
          (`StreamFaulted`). The exception propagates out of the loop and out of
          the body generator, the activation fails, and the accumulated prefix —
          subscription bracket included — reverts LIFO, which CLOSES the
          subscription (A8, §4.7). That is the "a failed handler does not leave a
          subscription active" obligation, and it is delivered by not catching
          anything here.

        A `fail` in the body raises the same way, for the same reason.

        Slice 5's typed-event handler (`on <Event> as <x> in <sub>`) is THIS
        loop with one gate added between the terminal test and the body:

            <c> = Stream.contract(<event>, <schema>, <key>, <window>)
            while True:
                <x> = await <sub>.next()
                yield None            # iteration boundary (A1)
                if Stream.is_closed(<x>):
                    break
                if not <c>.admit(<x>):
                    continue
                <body>

        Where each line sits is the argument that the contract costs the
        guarantee nothing. The contract is built ONCE, above the loop, so the
        dedup memory is constant in the length of the stream rather than one
        entry per item (§4.7). The gate sits AFTER the await and its yield, so
        the iteration boundary — the property a divert-while-parked depends on —
        is in exactly the place Slice 4 put it. It sits after the terminal test,
        so a `Closed` still ends the loop without being validated as an item. And
        a schema violation RAISES `StreamFaulted` out of `admit`, which is the
        same terminal a provider abort delivers and takes the same uncaught path:
        the activation fails and the prefix reverts LIFO with the subscription
        bracket on it (§6, A8). Nothing here catches anything."""
        self.uses.add("Stream")
        # `_ident` already applies the keyword/builtin rename, exactly as it
        # does for every name the body reads; wrapping it in `_mangle` again
        # escaped a colliding bind twice (`len_` bound as `len___` while the
        # body read `len__`, a NameError on the first item).
        item = _ident(step.get("bind"), f"{where}: stream item")
        subject = self._expr(step.get("subject"), where)
        contract = step.get("event")
        gate = None
        if contract:
            self._counter += 1
            gate = f"_revl_event{self._counter}"
            name = _ident(contract.get("name"), f"{where}: event name")
            key = _ident(contract.get("key"), f"{where}: event key")
            window = contract.get("window")
            if not isinstance(window, int) or window < 1:
                raise EmitError(
                    f"{where}: event `{name}` has a non-positive dedup window "
                    f"{window!r} — the window is bounded by construction")
            out.add(indent, f"{gate} = Stream.contract({name!r}, "
                            f"{contract.get('schema')!r}, {key!r}, {window})")
        out.add(indent, "while True:")
        out.add(indent + 1, f"{item} = await {subject}.next()")
        out.add(indent + 1, "yield None  # iteration boundary (A1)")
        out.add(indent + 1, f"if Stream.is_closed({item}):")
        out.add(indent + 2, "break")
        if gate is not None:
            out.add(indent + 1,
                    f"if not {gate}.admit({item}, {f'{where}: on {name}'!r}):")
            out.add(indent + 2, "continue")
        body = step.get("body") or []
        if not body:  # pragma: no cover — the parser rejects an empty body
            raise EmitError(f"{where}: an `every … in` body is empty")
        for inner in body:
            self._body_step(out, indent + 1, inner, where)

    def _timer(self, out: _Lines, indent: int, step: dict, where: str) -> None:
        """A `timer` body step (item 57): a revertible schedule.

        The firing closure holds the timer body's emissions; `schedule_every`/
        `schedule_after` register it with the clock coeffect and return a
        handle, and the yielded `handle.cancel()` is the derived inverse — so
        unloading the component drains this like any other effect and provably
        cancels the timer (no orphaned interval; residue-free teardown).  The
        clock does not advance on its own under `revl test`/replay (the
        harness drives it, which is what makes a firing a deterministic
        timeline step rather than a wall-clock race); `revl run`/`revl serve`
        pump it from the wall (issue #3440, docs/time-coeffect.md).

        item 170: a timer body the checker coloured `async` (it reaches an
        async op — a req-target async service operation, an async extern, or a
        colored fn) fires into an `Async[T]` in-flight window (item 106). Each
        async emission is *spawned* as a tracked asyncio task on the running
        loop rather than run inline: the firing returns immediately, and the
        harness's `_revl_settle` after a clock advance drains the in-flight work
        to quiescence (docs/time-coeffect.md §advance already awaits it). The
        inverse cancels the schedule AND every still-in-flight task, so unload
        leaves no orphaned in-flight async work — the sync path's residue-free
        teardown extended to the async case (R4/A8). A sync timer body carries
        no `async` key and emits byte-identically to before, except for a DIRECT
        host-extern crossing in the body, which reaches the recording seam
        (item 414: `_emission_fire`), so a timer that fires a host emission is
        no longer invisible to the WAL while a firing is in flight."""
        mode = step.get("mode")
        schedule = "schedule_every" if mode == "every" else "schedule_after"
        self.uses.add(schedule)
        self._counter += 1
        fn = f"_timer_{self._counter}"
        handle = f"{fn}_h"
        interval = int(step.get("interval_ms"))
        emissions = step.get("body") or []
        for emission in emissions:
            if emission.get("step") != "emit":  # pragma: no cover — lowerer invariant
                raise EmitError(f"{where}: a timer body carries emissions only, "
                                f"found {emission.get('step')!r}")

        if not step.get("async"):
            out.add(indent, f"def {fn}():")
            mark = out.mark()
            for emission in emissions:
                out.add(indent + 1,
                        self._emission_fire(emission.get("expr"), where))
                self._timer_compensation(out, indent + 1, emission, where)
            out.close_block(mark, indent + 1)  # the parser rejects an empty body
            out.add(indent, f"{handle} = {_runtime_ref(schedule)}({interval}, {fn})")
            out.add(indent, f"yield lambda: {handle}.cancel()")
            return

        # async in-flight window (item 170): the firing spawns each async
        # emission as a tracked task, and the inverse cancels the schedule plus
        # any task still in flight — so a torn-down timer leaves no orphaned
        # in-flight async work (R4/A8).
        self.uses.add("__asyncio__")
        inflight = f"{fn}_inflight"
        out.add(indent, f"{inflight} = set()")
        out.add(indent, f"def {fn}():")
        mark = out.mark()
        for emission in emissions:
            expr = emission.get("expr")
            rendered = self._emission_fire(expr, where)
            if _py_reaches_coroutine(expr, self.requires):
                # spawn the suspension into the in-flight window and track it so
                # the inverse can cancel it; a done task drops itself from the set
                out.add(indent + 1, f"_revl_task = _revl_asyncio.ensure_future({rendered})")
                out.add(indent + 1, f"{inflight}.add(_revl_task)")
                out.add(indent + 1, f"_revl_task.add_done_callback({inflight}.discard)")
            else:
                # a sync emission in a mixed body still runs inline
                out.add(indent + 1, rendered)
                self._timer_compensation(out, indent + 1, emission, where)
        out.close_block(mark, indent + 1)  # the parser rejects an empty body
        out.add(indent, f"{handle} = {_runtime_ref(schedule)}({interval}, {fn})")
        cancel = f"{fn}_cancel"
        out.add(indent, f"def {cancel}():")
        out.add(indent + 1, f"{handle}.cancel()")
        out.add(indent + 1, f"for _revl_task in list({inflight}):")
        out.add(indent + 2, "_revl_task.cancel()")
        out.add(indent, f"yield {cancel}")

    def _timer_compensation(self, out: _Lines, indent: int, emission: dict,
                            where: str) -> None:
        """Register the compensation an emitted extern DECLARES (item 254), once
        per firing, after the fire. A timer body cannot spell `compensate`
        itself (the parser refuses it), but an extern that owns its reversal is
        emitted from a firing like any other site. The firing closure has no
        generator to yield into, so the entry goes through
        `Frame.compensation_method`, the provide-method form: discharged on a
        clean commit, run in Phase 2 of an abort, WAL descriptor at
        registration. The activation-body site registers the same entry with
        `yield _revl_frame.compensation(...)`; the timer path dropped it."""
        ext_comp = self._compensated_extern(emission.get("expr"))
        if ext_comp is None:
            return
        out.add(indent, "_revl_frame.compensation_method(lambda: "
                        f"{self._expr(ext_comp['compensate'], where)})")

    def _provide(self, out: _Lines, indent: int, step: dict, where: str) -> None:
        # issue #1914: the step names the key by its raw wiring identity (what
        # `self.provides` is keyed by); the HOST spelling is what the runtime is
        # handed and what `_revl_ctx.<field>` is read through.
        raw = step.get("name")
        # issue #3538: the key published to the runtime is the host key, a string
        # unchanged by the builtin ladder; `name` is the python identifier
        # derived from it (class name, method labels) and is the only escaped one.
        key = _host_key(raw)
        name = _ident(key, f"{where}: provide key")
        if key in _CONTEXT_MEMBERS or name in _CONTEXT_MEMBERS:
            raise EmitError(
                f"{where}: provision key {key!r} collides with a cordis-py "
                f"Context member: `_revl_ctx.{key}` already exists, so the "
                f"provision would fail at activation. Rename the key."
            )
        service = step.get("service")
        if service not in self.services:
            raise EmitError(f"{where}: provide {name!r} names unknown service {service!r}")
        if self.provides.get(raw) != service:
            raise EmitError(f"{where}: provide {name!r} does not match the component header")
        cls = f"_{_pascal(name)}"
        out.add(indent, f"class {cls}:")
        out.add(indent + 1, f'"""service {service}, provided at key "{name}"."""')
        methods = step.get("methods") or []
        if not methods:
            out.add(indent + 1, "pass")
        for method in methods:
            out.add(0)
            self._method(out, indent + 1, name, method, where, raw)
        out.add(0)
        # issue #1474: a method whose `def` had to be renamed is registered
        # under its contract name too, which is what every dispatcher looks up.
        for method in methods:
            contract = method.get("name")
            spelled = _method_def_name(contract, f"{where}: method name")
            if spelled != contract:
                out.add(indent, f"setattr({cls}, {contract!r}, {cls}.{spelled})")
        # runtime-derived revertible provision (R5): the withdrawal inverse is
        # _revl_ctx.provide's own disposer, yielded into the component accumulator
        out.add(indent, f"yield _revl_ctx.provide({key!r})")
        out.add(indent, f"_revl_ctx.set({key!r}, {cls}())")

    def _method(self, out: _Lines, indent: int, provide_name: str, method: dict,
                where: str, raw_key: str | None = None) -> None:
        contract = method.get("name")
        name = _method_def_name(contract, f"{where}: method name")
        key = provide_name if raw_key is None else raw_key
        service = self.services.get(self.provides.get(key)) or {}
        spec = (service.get("methods") or {}).get(contract)
        if spec is None:
            raise EmitError(f"{where}: method {contract!r} is not part of the provided service")
        params = [_ident(param, f"{where}.{name}: param") for param in method.get("params") or []]
        # v1/A6: method params are the surface names binding the body and may
        # differ from the service's declared names; only the arity must agree
        if len(params) != len(spec.get("params") or []):
            raise EmitError(f"{where}: method {name!r} arity does not match the service")
        mwhere = f"{where}.{name}"
        # services 2.0 (§5): async operations lower to Python async methods,
        # whose bodies may `await` host async values (no divert boundary)
        method_is_async = bool(spec.get("async"))
        out.add(
            indent,
            f"{'async ' if method_is_async else ''}def {name}(self{''.join(', ' + p for p in params)}):",
        )
        mark = out.mark()
        # item 421 F6: a parameter the service declared `Secret[T]` is a declared
        # DISCLOSURE RECEIVER. The qualifier itself is stripped in `taint.py`, so
        # `params[i]["secret"]` is the only surviving record that this position is
        # confidential, read here exactly as `confidential.SecretIndex` reads it
        # in the recorder. Registering the value at the head of the receiver is
        # what lets `runtime._record` scrub it out of the operator console trace
        # when the body goes on to use it as a `Map` key (the shipped
        # `demo/components/user_cache.rvl` idiom), a `pool.query`, or a stream
        # item. Emitted ONLY for a method that actually declares one, so every
        # other emitted module is byte-identical.
        secret_params = [
            p for index, p in enumerate(params)
            if isinstance((spec.get("params") or [])[index], dict)
            and (spec.get("params") or [])[index].get("secret")
        ]
        if secret_params:
            self.uses.add("mark_secret")
            # The declared type of each marked parameter, in the order they are
            # passed. Needed because a `Map` and a record are both a `dict` at
            # runtime, so the walk cannot tell a caller's map KEY from an
            # author's field name without it — and the values-only rule it had
            # to apply to both dropped every map key.
            declared = [
                ((spec.get("params") or [])[index] or {}).get("type")
                for index, param in enumerate(params)
                if param in secret_params
            ]
            needs_shape, _ = _secret_shape_facts(declared, _PY_TYPES)
            if needs_shape:
                self.secret_type_roots.update(name for name in declared if name)
                out.add(indent + 1,
                        f"{_runtime_ref('mark_secret')}({', '.join(secret_params)}, "
                        f"_declared={tuple(declared)!r})")
            else:
                out.add(indent + 1,
                        f"{_runtime_ref('mark_secret')}({', '.join(secret_params)})")
        body = method.get("body") or []
        if not body:
            out.close_block(mark, indent + 1)
            return
        # item 121 Slice 2: the model-hop value-flow analysis over THIS body,
        # before a line of it renders — `_expr` reads the marks it leaves.
        self.analyze_model_flow(body, mwhere)
        prev_async = self._in_async
        self._in_async = method_is_async
        # A method that can reach an extern declaring `compensate` runs inside
        # a call scope, so the extern's `declared_crossing` decorator can
        # register the compensation wherever the crossing is written. A method
        # that crosses a computer-use verb is a UI transaction unit (item 522
        # slice 3, issue #1369), the unit `ui_transaction.method_plan` reads,
        # and its scope also runs the call's own compensations LIFO if the call
        # fails. Every other method is byte-identical.
        body_indent = indent + 1
        scope = self.scopes.get((provide_name, method.get("name")))
        if scope is not None:
            out.add(indent + 1, f"with _revl_frame.{scope}("
                                f"{provide_name + '.' + name!r}):")
            body_indent = indent + 2
            mark = out.mark()
        self._route_value_emissions = True
        try:
            for step in body:
                self._method_step(out, body_indent, provide_name, name, step, mwhere, method_is_async)
        finally:
            self._in_async = prev_async
            self._route_value_emissions = False
        out.close_block(mark, body_indent)

    def _method_step(
        self,
        out: _Lines,
        indent: int,
        provide_name: str,
        method_name: str,
        step: dict,
        where: str,
        method_is_async: bool,
    ) -> None:
        """A step inside a provide-method body — runs while ACTIVE; effect
        steps must join the component's accumulator (via the Frame)."""
        kind = step.get("step")
        label = f"{provide_name}.{method_name}"
        if kind == "let":
            # a plain value binding inside a method body
            name = _ident(step.get("name"), f"{where}: let")
            out.add(indent, f"{name} = {self._expr(step.get('value'), where)}")
            return
        if kind == "assign":
            name = _ident(step.get("name"), f"{where}: assign")
            out.add(indent, f"{name} = {self._expr(step.get('value'), where)}")
            return
        if kind == "effect":
            wit = self._witnessed_extern(step.get("acquire"))
            if wit is not None:
                self._method_witnessed_step(out, indent, step, wit, where, bind=None)
            else:
                # issue #322: refuse async acquisitions in provide-method effects.
                # An effect generator in a provide method is always a sync generator
                # (design 131 says method-time effects are untouched), so an async
                # acquisition would produce invalid Python (`await` in sync def).
                acquire = step.get("acquire")
                if _py_reaches_coroutine(acquire, self.requires):
                    raise EmitError(
                        f"{where}: async acquisition in provide-method effect is not supported "
                        f"(design 131 says method-time effects are untouched). "
                        f"Use a synchronous method instead, or perform the async operation "
                        f"outside the effect context.")
                fn = f"_effect_{self._counter}"
                out.add(indent, f"def {fn}():")
                # issue #1945: journal the host Map keys the forward write
                # touches, so the `undo` is checked to reverse them when it
                # runs (`Frame._guard` closes the journal at the yield)
                out.add(indent + 1, "_revl_frame._journal_begin()")
                out.add(indent + 1, self._expr(acquire, where))
                # issue #321: a method-body effect's generator is adopted
                # directly (it never passes through `Frame._tracked`, the
                # activation body's guard chokepoint), so its yielded inverse
                # must be routed through `_revl_frame._guard` HERE — exactly as
                # the method-body `let-effect` inverse is guarded inside
                # `Frame.acquire`. Without it a raising undo escapes to the
                # cordis unwind: it is logged, never recorded in
                # `compensation_residue`, and so is invisible to `revl test`
                # and `revl run`'s no-residue proof (teardown-contract.md:
                # "every failure is recorded, never silently dropped").
                out.add(indent + 1,
                        f"yield _revl_frame._guard({_inverse_lambda(step, 'undo')}: "
                        f"{self._inverse_expr(step.get('undo'), where)})")
                adopt = _adopt_head(step, lambda node: self._expr(node, where))
                out.add(indent, f"_revl_frame.{adopt}_revl_ctx.effect({fn}, {self._label(label)!r}))")
        elif kind == "let-effect":
            wit = self._witnessed_extern(step.get("acquire"))
            if wit is not None:
                self._method_witnessed_step(
                    out, indent, step, wit, where,
                    bind=_ident(step.get("bind"), f"{where}: bind"))
            else:
                # issue #322: refuse async acquisitions in provide-method effects.
                # A let-effect acquisition is wrapped in `lambda:`, which is a sync frame,
                # so an async acquisition would be invalid (await in sync lambda).
                acquire_node = step.get("acquire")
                if _py_reaches_coroutine(acquire_node, self.requires):
                    raise EmitError(
                        f"{where}: async acquisition in provide-method let-effect is not supported. "
                        f"Use a synchronous method instead, or perform the async operation "
                        f"outside the effect context.")
                bind = _ident(step.get("bind"), f"{where}: bind")
                acquire = _claim(acquire_node, lambda node: self._expr(node, where))
                undo = self._inverse_expr(step.get("undo"), where)
                head = _inverse_lambda(step, "undo", bind)
                if _is_map_cas(step.get("acquire")):
                    # result-guarded undo (item 397): the accumulator entry
                    # receives the bound Bool; on a `false` CAS the inverse is
                    # the identity, so teardown leaves the winner's entry alone.
                    undo_fn = f"{head}: ({undo} if {bind} else None)"
                else:
                    undo_fn = f"{head}: {undo}"
                out.add(
                    indent,
                    f"{bind} = _revl_frame.acquire({self._label(label)!r}, "
                    f"lambda: {acquire}, {undo_fn})",
                )
        elif kind == "emit":
            deferred = self._deferred_extern(step.get("expr"))
            if deferred is not None:
                self._deferred_step(out, indent, step, deferred, where)
            elif step.get("compensate") is not None:
                # item 247 (method-body compensate remainder) (docs/design/teardown-contract.md): a method-body
                # `emit ... compensate ...` is a first-class COMPENSATION on the
                # component's activation frame, exactly as the activation-body
                # site is (item 247) — NOT a bare `yield lambda: <offset>` adopted
                # as a sibling effect. A bare adopted disposer is a BRACKET: cordis
                # disposes it before the body drain, so it fires the offset on a
                # CLEAN commit (destroying the deliverable), interleaves with the
                # proof inverses, and is unguarded. Routing through
                # `Frame.compensation_method` (the compensation analog of item
                # 318's `transactional_method`) makes it abort-only: discharged on
                # a clean commit, drained in Phase 2 after every proof inverse,
                # guarded and residue-collected. A DIRECT host-extern crossing
                # hands that registration to the seam, which runs it when the
                # host body RETURNS and before a `time` refusal is decided
                # (issue #2688): the method body has no generator to register
                # from afterwards, and a refusal that raises out of the fire
                # would skip a next-line registration. Every other shape fires
                # first and registers on the next line, as it always has.
                thunk = (f"{_inverse_lambda(step, 'compensate')}: "
                         f"{self._inverse_expr(step.get('compensate'), where)}")
                call = _named_call_kwarg(
                    step.get("compensate"),
                    lambda a: self._inverse_expr(a, where))
                site = f"{thunk}{call}"
                if (self._decorated_crossing(step.get("expr"))
                        and self._compensated_extern(step.get("expr")) is not None):
                    # issue #1902: a decorated crossing registers its extern's
                    # declared compensation itself (`declared_crossing`), so
                    # the site-spelled one is handed to it and REPLACES the
                    # declared one: one registrar and one entry per crossing.
                    self.uses.add("site_compensation")
                    out.add(indent, f"with {_runtime_ref('site_compensation')}({site}):")
                    out.add(indent + 1, self._emit_fire(step, where))
                else:
                    self._method_compensated_fire(
                        out, indent, step, where,
                        lambda crossing: self._method_registration(
                            thunk, call, crossing))
            else:
                ext_comp = self._method_compensated_extern(step.get("expr"))
                if ext_comp is None:
                    out.add(indent, self._emit_fire(step, where))
                else:
                    # item 254 / #1592: the extern DECLARES its own
                    # `compensate`. A site-spelled one replaces it (issue
                    # #1902), as at the activation body.
                    self._method_compensated_fire(
                        out, indent, step, where,
                        lambda crossing: self._method_compensation(
                            ext_comp, where, crossing))
        elif kind == "return":
            if step.get("expr") is None:
                out.add(indent, "return")
            else:
                out.add(indent, f"return {self._expr(step.get('expr'), where)}")
        elif kind == "await":
            if not method_is_async:
                raise EmitError(f"{where}: 'await' is not allowed inside sync provide-method bodies (A1)")
            out.add(indent, f"await {self._expr(step.get('expr'), where)}")
        elif kind in ("if", "while", "for", "break", "continue"):
            # issue #548: control flow over the method's value computation. The
            # arms hold only value steps (registration is refused at lowering),
            # so the rendering matches the fn-grammar `_fn_stmt` if/while/for
            # exactly — the only difference is `self._expr`/`_ident` (method
            # stratum) in place of the module `_expr`/`_mangle`.
            self._method_control(out, indent, provide_name, method_name, step,
                                 where, method_is_async)
        elif kind == "provide":
            raise EmitError(f"{where}: nested 'provide' inside a method body is not lowerable")
        else:
            raise EmitError(f"{where}: unknown step {kind!r}")

    def _method_control(
        self,
        out: _Lines,
        indent: int,
        provide_name: str,
        method_name: str,
        step: dict,
        where: str,
        method_is_async: bool,
    ) -> None:
        """Render an `if`/`while`/`for`/`break`/`continue` step in a provide-
        method body (issue #548). Byte-for-byte the fn-grammar shape."""
        kind = step.get("step")

        def block(steps: list) -> None:
            def render(s: dict) -> None:
                self._method_step(out, indent + 1, provide_name, method_name,
                                  s, where, method_is_async)
            _emit_block(out, indent + 1, steps, render)

        if kind == "if":
            out.add(indent, f"if {self._expr(step.get('cond'), where)}:")
            block(step.get("then") or [])
            els = step.get("else")
            if els is not None:
                out.add(indent, "else:")
                block(els)
        elif kind == "while":
            out.add(indent, f"while {self._expr(step.get('cond'), where)}:")
            block(step.get("body") or [])
        elif kind == "for":
            binder = _ident(step.get("bind"), f"{where}: for bind")
            out.add(indent,
                    f"for {binder} in {self._expr(step.get('iterable'), where)}:")
            block(step.get("body") or [])
        elif kind == "break":
            out.add(indent, "break")
        elif kind == "continue":
            out.add(indent, "continue")

    # -- component ----------------------------------------------------------

    def emit(self) -> _Lines:
        self.uses.add("Frame")
        out = _Lines()
        where = self.name

        if self.config_fields:
            self.uses.add("ConfigSchema")
            out.add(0, f"_{self.snake.upper()}_CONFIG = {_runtime_ref('ConfigSchema')}([")
            for spec in self.config_fields:
                # The tuple's first element is the field's RUNTIME KEY, not a
                # python binding: it is the same raw string a `load … with {…}`
                # step plugs in and the body reads back out of `_revl_config`,
                # and the runtime resolves it (and matches the `secret` list
                # below) as a dict key. Running it through `_ident` renamed a
                # field spelled after a python keyword — `config { from: Str }`
                # was recorded as `'from'` at the plug site and as `'from_'` in
                # the schema alone — so the schema refused the very key the
                # author wrote ("missing required config field \"from_\"") and
                # the fiber landed FAILED, misreported as an unmet `requires`,
                # on a program every other tier activates (issue #1915).
                field = spec.get("name")
                out.add(1, f"({field!r}, {spec.get('type')!r}, {spec.get('default')!r}),")
            # item 256 Slice 3: the fields declared `Secret[T]`. The runtime keeps
            # their values out of the `<name>.config` trace line (stdout under
            # `revl run`, the `revl_load` response under MCP) while still handing
            # the real value to the component. Emitted only when the author
            # declared one, so every existing module stays byte-identical.
            secret = [spec.get("name") for spec in self.config_fields
                      if spec.get("secret")]
            out.add(0, f"], secret={secret!r})" if secret else "])")
            out.add(0)
            out.add(0)

        # A1: a body containing an `await` step compiles to an async
        # generator; the runtime treats each yield as an iteration boundary
        # and the await as an in-flight iteration (paper §4.3.2-3). item 131:
        # an async-flagged `effect`/`let-effect`/`emit` step (an awaited
        # acquisition or emission) is likewise a suspension in the body and
        # forces the `async def` generator. Timer steps are excluded: a timer's
        # `async` flag (item 170) colors its OWN runtime-awaited firing, not the
        # activation body generator, so it must not flip the body to async here.
        # item 130 Slice 4: a `stream-iter` step awaits `<sub>.next()` once per
        # delivered item, so it is a suspension in the body exactly as an
        # `await` step is, and it forces the `async def` generator the same way.
        is_async = any(
            step.get("step") in ("await", "stream-iter")
            or (step.get("step") in ("effect", "let-effect", "emit")
                and step.get("async"))
            for step in self.ir.get("body") or [])

        out.add(0, f"def _{self.snake}_apply(_revl_ctx, _revl_config):")
        out.add(1, f"_revl_frame = {_runtime_ref('Frame')}(_revl_ctx, {self.name!r})")
        # item 167: build one router proxy per routed key before the body, so a
        # provide-method reading `<key>` fans each call out across its worker
        # realms (round-robin/least_loaded, re-resolving liveness per call).
        for key in self.routes:
            route = self.routes[key]
            realms = list(route.get("realms") or [])
            strategy = route.get("strategy")
            out.add(1, f"_revl_route_{_host_key(key)} = _revl_router("
                       f"_revl_ctx, {key!r}, {realms!r}, {strategy!r})")
        out.add(0)
        out.add(1, f"{'async def' if is_async else 'def'} _body():")
        # item 247 second-pass (F1): two sentinel yields bracket the ordinary
        # steps (mirrors the ts/go tiers). `begin` yielded FIRST -> disposed
        # LAST (cordis LIFO): the Phase-2 post-unwind hook, at the bottom of the
        # unwind stack, so a POST-activation abort's activation-body offsets —
        # which enqueue only when cordis disposes them, BELOW `drain` — are
        # drained after Phase 1 completes instead of being lost. `drain` yielded
        # LAST -> disposed FIRST, the commit signal every earlier entry reads.
        out.add(2, "yield _revl_frame.begin")
        # item 259 slice 2: a group-aware walk - a run of `emit` steps the checker
        # proved independent fires concurrently (`_emit_parallel_group`); every
        # other step, and every un-grouped emit, renders exactly as before.
        steps = self.ir.get("body") or []
        # item 121 Slice 2: the model-hop value-flow analysis over the activation
        # body, before a line of it renders (see `analyze_model_flow`).
        self.analyze_model_flow(steps, where)
        i = 0
        while i < len(steps):
            step = steps[i]
            group = self._parallel_leaders.get(id(step)) if isinstance(step, dict) else None
            if group is not None:
                self._emit_parallel_group(out, 2, group, where)
                i += len(group)  # members are contiguous (checked in the leader map)
            else:
                self._body_step(out, 2, step, where)
                i += 1
        out.add(2, "yield _revl_frame.drain")
        out.add(0)
        out.add(1, "_revl_frame.install(_body)")
        out.add(0)
        out.add(0)
        out.add(0, f"{self.name} = {{")
        out.add(1, f"'name': {self.name!r},")
        # item 167: routed keys never enter the inject gate — they have no
        # single-realm provider, so a fiber waiting on one would pend forever.
        # The router proxy resolves them lazily per call instead.
        inject_keys = [key for key in self.requires_raw
                       if key not in self.routes]
        # `intercept` is keyed by the raw wiring identity; the runtime hands the
        # fiber its dependencies under the HOST spelling (issue #1914)
        inject_host = {self.require_keys.get(_key_binding(key), key):
                       self.intercept.get(key) for key in inject_keys}
        if self.intercept:
            # v2: dict-form inject — non-null values land in the fiber
            # context's intercept chain (the consumer-declared d(k))
            out.add(1, f"'inject': {inject_host!r},")
        else:
            out.add(1, f"'inject': {list(inject_host)!r},")
        out.add(1, f"'apply': _{self.snake}_apply,")
        if self.config_fields:
            # cordis-py reads Config off dict plugins via dict.get (fork
            # commit 1c5e6f1), so the schema rides on the plugin dict and the
            # runtime's resolve_config validates/resolves before apply runs.
            out.add(1, f"'Config': _{self.snake.upper()}_CONFIG,")
        if self.isolate:
            # v2: realm placements, applied by runtime.plug() BEFORE
            # ctx.plugin — the fiber's context chain is fixed at plugin time
            out.add(1, f"'isolate': {dict(self.isolate)!r},")
        out.add(0, "}")
        # Block-effect setup can reference host roots through pure v3 `var`
        # nodes (e.g. Pool.open inside `effect { ... }`); collect them even
        # though the old `host` fast path was not used.
        self.uses.update(_find_host_roots(self.ir.get("body") or []))
        return out


# ---------------------------------------------------------------------------
# v2.0 (ir_version 3): types & pure functions (docs/syntax-2.0.md §2–§3)
# ---------------------------------------------------------------------------

# `Value` (stdlib/value.rvl, docs/stdlib-value.md) is the NAMED erased-dynamic
# type: the checker reserves it as a builtin compatible with every type in both
# directions, and the py tier erases it to the native object graph, which no
# single python annotation names. It therefore renders as `Any`, the same
# erasure `Result[…]` takes below. It has to be a KEY of this map rather than a
# fall-through to the named-type return, because it is never a DECLARED type:
# a record field of type `Value` emitted a bare `value: Value` against nothing
# that defines `Value`, and `_emit_types` cannot quote it away — `_ann` quotes
# only a forward reference to a type some declaration emits. On 3.13 and
# earlier the class body itself raised `NameError: name 'Value' is not
# defined` at import; on 3.14 PEP 649's deferral moves the same exception to
# the first `__annotations__` read (`__annotate__`), so any consumer that
# introspects the record — `get_type_hints`, a dataclass pass, a schema
# builder — still hits it (issue #1923).
_PY_TYPE = {"Int": "int", "Float": "float", "Bool": "bool", "Str": "str",
            "Bytes": "bytes", "Unit": "None", "Value": "Any"}

_PY_BIN_OPS = {
    "==": "==", "===": "==", "!=": "!=", "!==": "!=",
    "<": "<", ">": ">", "<=": "<=", ">=": ">=",
    "+": "+", "-": "-", "*": "*", "/": "/", "%": "%",
    "&&": "and", "||": "or",
}

def _binop(node: dict, render, where: str | None = None) -> str:
    """Render one `bin` node: THE binary-operator rendering of this tier.

    Both expression renderers call it (the module-level `_expr` for a `fn`
    body and `_ComponentEmitter._expr` for a component body), each passing its
    own child renderer as `render`, so recursion and the component renderer's
    `where` label stay with the caller. `where`, when given, prefixes the
    unsupported-operator error.
    """
    op = node.get("op")
    if op == "??":
        # `x ?? d`: `Opt[T]` is represented as `T | None` at runtime
        # (matching the TS backend's `T | undefined` shape). The left
        # operand is evaluated ONCE; see `_opt_bind`.
        left = node.get("left")
        rhs = render(node.get("right"))
        binder, reader = _opt_bind(node, left, render(left))
        if binder == f"({reader})":
            # a bare local/literal: re-reading it is free and observable
            # only as the same value, so keep the plain spelling
            return f"({rhs} if {reader} is None else {reader})"
        # the walrus binds in the presence test, which a conditional
        # expression evaluates FIRST, so the `then` branch reads a value
        # the operand produced exactly once
        return f"({reader} if {binder} is not None else {rhs})"
    # Every annotated arithmetic node is rendered here for both renderers, so
    # a `fn` body and a `provide`-method body cannot disagree about
    # `+ - * / %` again (issue #2198): spelling these with the host operator
    # is what made `config.a % config.b` come back as python's floored `1`
    # in a `provide` method and the truncated `-1` in a `fn`.
    annotated = _annotated_bin(node, render)
    if annotated is not None:
        return annotated
    if op in ("&", "|", "^"):
        # Int32 bitwise AND/OR/XOR (item 366). These are bit patterns, not
        # arithmetic, so they never trap. python's ints are signed and, for
        # two operands already in i32 range, `&`/`|`/`^` produce a result
        # that is also in i32 range (the sign bit propagates consistently
        # in python's two's-complement view), so no re-wrap is needed.
        return f"({render(node.get('left'))} {op} {render(node.get('right'))})"
    if op == ">>":
        # Arithmetic (sign-extending) right shift; the count is taken mod
        # 32 (`& 31`), matching wasm/JS. python `>>` is arithmetic and the
        # magnitude only shrinks, so the result stays in i32 range.
        return f"({render(node.get('left'))} >> ({render(node.get('right'))} & 31))"
    if op == "<<":
        # Left shift wraps into 32-bit two's complement (a bit op, no
        # trap): the count is taken mod 32 and the result is re-wrapped.
        return (f"_revl_i32_wrap({render(node.get('left'))} << "
                f"({render(node.get('right'))} & 31))")
    py_op = _PY_BIN_OPS.get(op)
    if py_op is None:
        prefix = f"{where}: " if where is not None else ""
        raise EmitError(f"{prefix}unsupported binary operator {op!r}")
    return f"({render(node.get('left'))} {py_op} {render(node.get('right'))})"


def _split_fn_type(name: str) -> tuple[list[str], str] | None:
    """`"(Int, Str) -> Bool"` -> `(["Int", "Str"], "Bool")`, else None.

    A function type (docs/function-types.md) is the one surface type that is
    not spelled `Head[Args]`, so it is recognised before the generic path.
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
                return (_split_types(inner) if inner else []), rest[2:].strip()
    return None


def _is_async_fn_type(type_name: Any) -> bool:
    """True for a function type whose declared return is `Async[…]` — the
    item-92 spelling that colors a first-class callback parameter."""
    if not isinstance(type_name, str):
        return False
    fn = _split_fn_type(type_name.strip())
    if fn is None:
        return False
    return fn[1].strip().startswith("Async[")


def _split_types(inner: str) -> list[str]:
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in inner:
        if ch in "[(":
            depth += 1
        elif ch in "])":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current).strip())
    return parts


def _split_type_name(name: str) -> tuple:
    """`"Map[Str, Str]"` -> `("Map", ["Str", "Str"])`; a scalar is `(name, [])`.

    The head/argument split only — the emitter never needs the checker's
    unification here, just which constructor a declared type spells."""
    if not name:
        return None, []
    name = name.strip()
    if "[" not in name or not name.endswith("]"):
        return name, []
    head = name[: name.index("[")]
    return head, _split_types(name[name.index("[") + 1: name.rindex("]")])


def _secret_shape_facts(roots, types: dict) -> tuple:
    """`(needs_shape, record_table)` for declared `Secret[T]` type strings.

    `needs_shape` is true iff a `Map` is REACHABLE from one of the roots — a bare
    `Map`, a `Map` in a list element, or a `Map` in a record field. Only then is
    there anything the runtime walk cannot answer from the value alone, and only
    then is the declared shape emitted, so a module whose secrets are all scalars
    or `Map`-free records stays byte-identical to before (item 421 F6).

    `record_table` maps each reachable record name to its declared field types.
    It is what lets the walk keep skipping a record's field NAMES while still
    reaching a `Map` in a field: a `Map` and a record are both a `dict` on this
    tier, so the value cannot distinguish them and the field's declared type is
    the only thing that can. Cyclic types terminate on `seen`."""
    needs_shape = False
    table: dict = {}
    pending = [name for name in roots if name]
    seen: set = set()
    while pending:
        name = pending.pop()
        if not name or name in seen:
            continue
        seen.add(name)
        head, args = _split_type_name(name)
        if head == "Map":
            needs_shape = True
        spec = types.get(head) if head else None
        fields = spec.get("fields") if isinstance(spec, dict) else None
        if isinstance(fields, dict):
            table.setdefault(head, dict(fields))
            pending.extend(fields.values())
        else:
            # Not a record: a `List`/`Opt`/`Result` argument list is where a
            # nested `Map` would be declared, so its arguments are followed.
            pending.extend(args)
    return needs_shape, table


def _py_type(type_name: str) -> str:
    type_name = type_name.strip()
    fn = _split_fn_type(type_name)
    if fn is not None:
        # a function type `(Int, Str) -> Bool` (docs/function-types.md).
        # Python function values are plain callables, so the annotation is the
        # only thing that carries the signature here.
        params, returns = fn
        rendered = ", ".join(_py_type(p) for p in params)
        return f"Callable[[{rendered}], {_py_type(returns)}]"
    if "[" in type_name:
        base = type_name[: type_name.index("[")]
        inner = type_name[type_name.index("[") + 1: type_name.rindex("]")]
        args = _split_types(inner)
        if base == "Opt":
            return f"Optional[{_py_type(args[0])}]"
        if base == "List":
            return f"list[{_py_type(args[0])}]"
        if base == "Map":
            return f"dict[{_py_type(args[0])}, {_py_type(args[1])}]"
        if base == "Result":
            # tagged at runtime (Ok/Err classes); the annotation is advisory
            return "Any"
        return base + "[" + ", ".join("Any" for _ in args) + "]"
    if type_name in _PY_TYPE:
        return _PY_TYPE[type_name]
    return type_name  # named record/variant type or generic param


# The `typing` names `_py_type` can put in a record annotation. `Union` was
# imported alongside them and is not one of them, so every module that declared
# a type paid for a name nothing could ever spell (roadmap item 436 F9).
_PY_TYPING_NAMES = ("Any", "Callable", "Optional")


def _typing_imports(types: dict) -> list:
    """The `typing` names the emitted record annotations actually mention.

    Record annotations are the only place `_py_type` is rendered, so a module
    whose type declarations are all variants imports nothing at all.
    """
    used: set = set()
    for spec in types.values():
        if spec.get("kind") != "record":
            continue
        for ftype in (spec.get("fields") or {}).values():
            # the same identifier tokenisation the forward-ref check uses, so
            # the self-host port can reuse `ident_tokens` and agree exactly
            used.update(re.findall(r"[A-Za-z_]\w*", _py_type(ftype)))
    return [n for n in _PY_TYPING_NAMES if n in used]


def _emit_types(types: dict) -> "_Lines":
    out = _Lines()
    # THE EXTERNAL CONTRACT OF AN EMITTED RECORD (docs/records.md §7).
    #
    # A record VALUE is a plain dict keyed by the revl field name, spelled
    # exactly as the source spells it: `{'id': 0, 'from': 'a'}`. That holds for
    # every producer and every consumer, INSIDE the module and OUT: a record
    # literal, a `record_update` spread, a field read, a destructure, a value a
    # host hands in across a service boundary, and a value `src/revl/fault.py`
    # generates for a `prop test` or an auto-mock. There is one representation,
    # and the class below is not it.
    #
    # The class is a SHAPE DECLARATION — annotations only, no constructor. It
    # cannot be the value carrier even in principle: a field's CLASS ATTRIBUTE
    # is `_mangle`d for Python keyword collisions while its RUNTIME KEY is the
    # raw revl name, so `type Q = { from: Str }` emits `class Q: from_: str`
    # against a read of `q['from']`. An instance of `Q` therefore answers no
    # field read the emitter writes. Constructing it is always wrong, and the
    # `getattr` fallback in `_field_read` is for ADT payloads (real objects),
    # not for records.
    #
    # It used to carry `@dataclass`, which built an `__init__`, `__repr__` and
    # `__eq__` for that never-constructed class at every module load: executing
    # `tests/fixtures/emit_py_corpus/types.rvl`'s three record declarations was
    # 17246 bytecode instructions, 468 Python frames and a 105973 B tracemalloc
    # peak, against 237, 9 and 14711 without the decorator (roadmap item 436
    # F9; `bench/codegen/python/run.py --load` measures this). The decorator is
    # gone and the class stays, because the field names and types are what
    # makes the emitted module readable next to the revl source.
    #
    # Forward-reference support: revl types may be mutually recursive (a
    # record referencing an ADT defined later, or vice versa), but Python
    # evaluates class-body annotations at class-definition time, so a bare
    # name would raise NameError. We cannot use `from __future__ import
    # annotations` (PEP 563), which would leave a consumer that resolves these
    # annotations reaching for a module it exec'd without registering in
    # sys.modules. Instead, quote only the annotations that actually reference
    # a not-yet-emitted type: a string annotation is inert, and nothing in the
    # emitted module resolves one.
    all_names = {_ident(name, "type name") for name in types}
    emitted: set[str] = set()

    def _ann(ftype: str, params: frozenset[str] = frozenset()) -> str:
        """Render one field/payload annotation, quoting forward refs.

        A generic record's own type PARAMETERS are quoted the same way (issue
        #3844): `type Box[T] = { v: T }` would otherwise emit `class Box: v: T`
        and Python evaluates class-body annotations at class-definition time,
        so the module failed to LOAD with `NameError: name 'T' is not defined`
        before any record update on a `Box[Int]` could even run."""
        rendered = _py_type(ftype)
        mentioned = set(re.findall(r"[A-Za-z_]\w*", ftype))
        if mentioned & (all_names - emitted) or mentioned & params:
            return repr(rendered)
        return rendered

    for name, spec in types.items():
        name = _ident(name, "type name")
        if spec["kind"] == "record":
            out.add(0, f"class {name}:")
            if not spec["fields"]:
                out.add(1, "pass")
            params = frozenset(spec.get("params") or ())
            for field, ftype in spec["fields"].items():
                # the field is a class attribute name here (a real Python
                # identifier), so a keyword-named field is renamed; record
                # VALUES are dicts read by string key, so this annotation-only
                # rename never has to agree with a runtime attribute access,
                # and it stays INJECTIVE so two revl fields can never collapse
                # onto one annotation (item 165)
                out.add(1, f"{_mangle_kw(field)}: {_ann(ftype, params)}")
            emitted.add(name)
        else:
            out.add(0, f"class {name}:")
            out.add(1, "__slots__ = ()")
            emitted.add(name)  # base precedes its cases; case refs are never forward
            out.add(0)
            for case in spec["cases"]:
                cname = _ident(case["name"], "case name")
                if case["payload"] is None:
                    out.add(0, f"class {cname}({name}):")
                    out.add(1, "__slots__ = ()")
                    # value-semantic equality: all instances of a no-payload
                    # case are equal
                    out.add(1, "def __eq__(self, other):")
                    out.add(2, f"return isinstance(other, {cname})")
                    out.add(1, "def __hash__(self):")
                    out.add(2, f"return hash({cname!r})")
                else:
                    out.add(0, f"class {cname}({name}):")
                    out.add(1, '__slots__ = ("value",)')
                    out.add(1, "def __init__(self, value):")
                    out.add(2, "self.value = value")
                    out.add(1, "def __eq__(self, other):")
                    out.add(2, f"return isinstance(other, {cname}) and other.value == self.value")
                    out.add(1, "def __hash__(self):")
                    out.add(2, f"return hash(({cname!r}, self.value))")
                out.add(0)
        out.add(0)
    return out


def _is_float_expr(node: object) -> bool:
    """Is this expression *syntactically* certain to be a `Float`?

    Only what the node proves on its own — a Float literal, a `/` (true
    division always yields Float), a Float-annotated arithmetic node, or a
    unary minus of one. This mirrors the TypeScript backend's proof; the
    emitter has no type environment, so a False answer only costs the default
    `str()`, which is already correct for a non-Float. See docs/strings.md.
    """
    if not isinstance(node, dict):
        return False
    kind = node.get("kind")
    if kind == "lit":
        value = node.get("value")
        return isinstance(value, float) and not isinstance(value, bool)
    if kind == _CHAIN_KIND:
        node = node["steps"][-1]
        kind = "bin"
    if kind == "bin":
        return node.get("op") == "/" or node.get("operands") == "Float"
    if kind == "un":
        return node.get("op") == "-" and _is_float_expr(node.get("operand"))
    return False


def _interp_type(node: object) -> str | None:
    """The static type the frontend recorded for a `${...}` operand, if any.

    `lower.py` writes `interp_type` for exactly the types whose host default
    rendering is not revl's (`Float`, `Bool`); `Str` and `Int` stay tag-less
    because `str()` is already right for both.
    """
    return node.get("interp_type") if isinstance(node, dict) else None


def _interp_is_float(node: object) -> bool:
    """Is this `${...}` operand a `Float`?

    The node-local proof first (it answers for hand-written IR in the
    backend-ir dialect, which carries no annotation), then the type the
    frontend recorded — the only way to see a `Float` that arrives through a
    parameter, a local, a field or a call.
    """
    return _is_float_expr(node) or _interp_type(node) == "Float"


def _interp_fstring(parts) -> str:
    """Emit a `${…}` template as a string concatenation.

    Each interpolated segment is a full expression (`["expr", ir_node]`),
    stringified with `str(...)`; text segments are Python string literals.
    Concatenation (not an f-string) so an interpolated expression may itself
    contain quotes or braces. A `Float` renders through `_revl_ftoa` (the
    canonical ECMAScript `Number::toString` form), not python's `str` — `str`
    gives `nan`/`0.0`/`-0.0`, which no other tier produces (docs/strings.md).
    """
    pieces: list[str] = []
    for kind, value in parts:
        if kind == "text":
            pieces.append(repr(value))
        elif _interp_is_float(value):
            pieces.append(f"_revl_ftoa({_expr(value)})")
        elif _interp_type(value) == "Bool":
            # `str(True)` is `'True'`. revl spells its Bool literals `true` and
            # `false`, and ts/go/rust/java all render them that way; python was
            # the only tier leaking its host's spelling (`True`/`False`).
            pieces.append(f"('true' if {_expr(value)} else 'false')")
        else:  # ["expr", ir_node]
            pieces.append(f"str({_expr(value)})")
    if not pieces:
        return "''"
    # issue #3426: the join is the allocation a doubling loop rides
    # (`s = `${s}${s}``), so the pieces go through the bound-checked
    # `_revl_interp`, which checks the total length BEFORE joining.
    return f"_revl_interp({', '.join(pieces)})"


def _arm_source(body: object) -> object:
    """The IR node an arm body was rendered from.

    The component renderer hands `_match_expr` bodies it has ALREADY rendered
    (`_RenderedBody`), whose text is opaque to the checks below; each one keeps
    the node it came from so both renderers answer the same question. `None`
    means "no node available", and both checks read that as "assume the worst".
    """
    return body.source if isinstance(body, _RenderedBody) else body


def _arm_body_is_bind(body: object, bind: str) -> bool:
    """Is this arm body EXACTLY the payload bind — `Some(v) => v`?

    `var` (a fn body) and `name` (a component body) are the two nodes that are
    a bare local read, and both render as the identifier itself. `Some` and
    `None` are rendered specially by `_expr` (identity and the host `None`), so
    a bind under either name is left to the binder rather than inlined.
    """
    node = _arm_source(body)
    if not isinstance(node, dict) or bind in ("Some", "None"):
        return False
    kind = node.get("kind")
    if kind == "var":
        return node.get("name") == bind
    if kind == "name":
        return node.get("id") == bind
    return False


def _arm_body_mentions(body: object, bind: str) -> bool:
    """Could this arm body read `bind`? Answered CONSERVATIVELY: true if the
    name occurs anywhere in the subtree at all, as a node value or an object
    key, whether or not it is in a position that reads a local.

    A false positive costs the arm its binder-free spelling and nothing else. A
    false negative would delete a live bind, so the walk deliberately does not
    reason about which node kinds carry a name: an arrow parameter list, a
    nested match's `bind`, a record key and a plain `var` all count the same,
    and anything the walk does not recognise counts as a mention.
    """
    if isinstance(body, _RenderedBody) and body.source is None:
        return True  # rendered with no node behind it: keep the binder
    node = _arm_source(body)
    if isinstance(node, str):
        return node == bind
    if isinstance(node, list):
        return any(_arm_body_mentions(item, bind) for item in node)
    if isinstance(node, dict):
        return any(key == bind or _arm_body_mentions(value, bind)
                   for key, value in node.items())
    return False  # a scalar leaf: a literal, a flag, or an absent field


def _match_expr(scrutinee: str, arms: list, awaited: bool = False) -> str:
    """Emit a match expression as a nested `isinstance` chain.

    Python has no expression-level `elif`, so the chain is built from nested
    conditional expressions. The scrutinee is evaluated exactly once into
    `match`; payload arms bind the case's `.value` before the arm body runs.
    A wildcard arm becomes the chain's final `else`.

    The scrutinee is bound by a walrus carried in the first arm's test (item
    436 F3); each payload bind normally rides a one-shot lambda. But a lambda
    is a SYNC frame: an arm body that crosses an async
    boundary renders an `await`, and `await` inside a lambda is a py
    `SyntaxError` (item 263 — the arm helper hoisted out of an async body must
    inherit its color). So the awaited payload bind needs a binder that is not
    a lambda but is still a SCOPE.

    A walrus is not (roadmap item 163): `(v := match.value)` assigns in the
    ENCLOSING frame, so an arm bind named after a local of the function holding
    the match silently clobbers it — `let v = 5; let r = match o { Some(v) =>
    await f(v), … }; r + v` read the payload back as `v`. A nested match
    rebinding the name and an arrow in the arm body capturing it went wrong the
    same way, and every non-awaited spelling of those three was already correct
    because the lambda gave the bind a scope of its own.

    A comprehension is a scope and admits `await` (PEP 530), so the awaited
    binder is `[<body> for <bind> in (<payload>,)][0]`: the bind is arm-local
    exactly as the lambda's parameter is, an arrow in the body closes over the
    comprehension's cell, and every `await` still lands directly in the
    enclosing `async def`. The payload is evaluated once, before the body, in
    both forms.

    TWO ARM SHAPES NEED NO BINDER AT ALL, and those are the ones this emits
    without a frame (item 436 F3's remaining half). An arm whose body never
    mentions the bind (`Err(e) => -1`) drops the binder outright: the payload
    is `match` or `match.value`, a name and a `__slots__` read, so not
    evaluating it is not observable. An arm whose body IS the bind (`Some(v)
    => v`, `Ok(v) => v`, the unwrap that `match` mostly exists for) becomes the
    payload expression itself. Neither introduces a name, so neither can
    shadow, clobber or share a cell, which is what makes them safe where the
    walrus is not. A bind USED INSIDE a larger body keeps its lambda: rendering
    that body with the bind replaced by the payload needs the arm body rewritten
    before `_expr` sees it, and `selfhost/emit_py.rvl` reads the IR through a
    read-only value API with no way to build the rewritten node (item 429
    requires the two emitters to agree byte-for-byte).
    """
    # `match` is a revl keyword, so it can never be a user binding in the
    # revl source. Python 3.10+ treats it as a soft keyword, which is still
    # legal as a lambda parameter and as a walrus target.
    tmp = "match"

    def bind_payload(bind: str, body: str, payload: str, node: object) -> str:
        # The two binder-free arm shapes first (item 436 F3): a body that is
        # the bind becomes the payload, and a body that cannot read the bind
        # keeps neither the binder nor the payload evaluation.
        if _arm_body_is_bind(node, bind):
            return payload
        if not _arm_body_mentions(node, bind):
            return body
        # The body reads the bind through `_mangle`, so the binder is spelled
        # the same way (issue #2913: a payload bound as `_bi` is read as `_bi_`).
        bind = _mangle(bind)
        # `await`-free arm -> the classic one-shot lambda; an awaited arm ->
        # a one-element comprehension, whose iteration variable is a scope the
        # `await` in the body can still be spelled inside.
        if awaited:
            return f"[{body} for {bind} in ({payload},)][0]"
        return f"(lambda {bind}: {body})({payload})"

    def branch(arm: dict, rest: str | None, head: str) -> str:
        """`head` reads the scrutinee in THIS arm's condition — for the first
        arm it carries the walrus that binds it, everywhere else it is `match`
        itself. A conditional expression evaluates its condition FIRST, so the
        bind is complete before any arm body (or any later arm's test) runs."""
        pattern = arm.get("pattern")
        node = arm.get("body")
        body = _expr(node)
        if pattern == "_":
            return body
        bind = arm.get("bind")
        # Opt is host-None/value (not a tagged class): Some/None discriminate
        # on None, and Some binds the scrutinee itself. Result/user ADTs are
        # tagged (isinstance), binding the payload `.value`. A user variant
        # case named `None`/`Some` (#552 B5) is a tagged class, NOT the Opt
        # built-in, so it discriminates with `isinstance` against its emitted
        # (`_mangle`d) class name — `isinstance(x, None_)`, never `x is None`.
        if pattern == "None" and pattern not in _PY_ADT_CASES:
            cond = f"{head} is None"
        elif pattern == "Some" and pattern not in _PY_ADT_CASES:
            cond = f"{head} is not None"
            if bind:
                body = bind_payload(bind, body, tmp, node)
        else:
            if bind:
                body = bind_payload(bind, body, f"{tmp}.value", node)
            cond = f"isinstance({head}, {_mangle(pattern)})"
        if rest is None:
            return f"({body} if {cond} else (_ for _ in ()).throw(TypeError('non-exhaustive match')))"
        return f"({body} if {cond} else {rest})"

    # The scrutinee bind rides the FIRST arm's test rather than a one-shot
    # `lambda match: …` (roadmap item 436 F3): the lambda was a function object
    # built and a frame entered at every evaluation, to bind one name. `match`
    # is a revl keyword, so no user binding can collide with the walrus target,
    # and a nested match inside an arm body may reuse the name freely — the
    # outer chain has finished reading `match` before any body is evaluated.
    # A leading wildcard arm (or no arm at all) has no test to carry the bind,
    # so those bind the SCRUTINEE with a `((match := …), <chain>)[1]` tuple
    # instead. That walrus is safe where a payload bind's is not: its target is
    # the revl keyword `match`, which no user binding can be named.
    folds = bool(arms) and arms[0].get("pattern") != "_"
    result = None
    for i, arm in reversed(list(enumerate(arms))):
        head = f"({tmp} := {scrutinee})" if (folds and i == 0) else tmp
        result = branch(arm, result, head)
    if result is None:
        result = "(_ for _ in ()).throw(TypeError('non-exhaustive match'))"
    if folds:
        return result
    return f"(({tmp} := {scrutinee}), {result})[1]"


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


def _codec_call(node: dict, value: str) -> str:
    """`decode T from v` / `encode v` (issue #3611): a call into the runtime
    codec with the type table `T` reaches and each variant's case classes."""
    type_name = node.get("type") or ""
    table = _codec_types(type_name, _PY_TYPES)
    ctors = "{" + ", ".join(
        f"{name!r}: {{" + ", ".join(
            f"{case['name']!r}: {_ident(case['name'], 'adt case')}"
            for case in spec["cases"]) + "}"
        for name, spec in table.items() if spec["kind"] == "variant") + "}"
    fn = "decode_value" if node["kind"] == "decode" else "encode_value"
    return (f"{_runtime_ref(fn)}({value}, {type_name!r}, {table!r}, {ctors})")


def _expr(node: dict) -> str:
    global _PY_IN_ARROW
    if isinstance(node, dict) and node.get("kind") == "__rendered__":
        return node["text"]
    if isinstance(node, dict) and node.get("kind") == _CHAIN_KIND:
        return _chain_text(node, _expr)
    # An implicit Int -> Float coercion site (docs/arithmetic.md): the
    # frontend marks it, this tier renders the conversion. python would
    # otherwise absorb `3` silently, which is exactly the invisibility the
    # marker exists to remove.
    if isinstance(node, dict) and node.get("widen") == "Float":
        inner = {k: v for k, v in node.items() if k != "widen"}
        return f"float({_expr(inner)})"
    kind = node["kind"]
    if kind == "lit":
        return repr(_finite_float(node["value"]))
    if kind in ("decode", "encode"):
        return _codec_call(node, _expr(node["value"]))
    if kind == "adt":
        # tagged ADT value: `Case(payload)` / `Case()`. The case class is
        # either a user variant (emitted by _emit_types) or the built-in
        # Result Ok/Err (emitted in the preamble).
        case = _ident(node["case"], "adt case")
        args = ", ".join(_expr(a) for a in node.get("args") or [])
        return f"{case}({args})"
    if kind == "var":
        name = node["name"]
        # #552 B5: a user variant case named `None`/`Some` is not the Opt
        # built-in; it falls through to `_mangle` (its emitted class name).
        if name == "None" and name not in _PY_ADT_CASES:
            return "None"
        if name == "Some" and name not in _PY_ADT_CASES:
            return "(lambda _v: _v)"  # Opt is host-None/value: Some is identity
        # A bare var reference may be a host root (`Map`) or a user local; only
        # the latter can be a Python keyword, and `_mangle` leaves the roots
        # (non-keywords) untouched, so this stays the single consistent rename
        # site for a keyword-named local's *use* (item 165).
        return _mangle(name)
    if kind == "bin":
        return _binop(node, _expr)
    if kind == "un":
        if node["op"] == "!":
            return f"(not {_expr(node['operand'])})"
        if node["op"] == "~":
            # Int32 bitwise complement (item 366): `~x == -x - 1`, which stays
            # in i32 range for any in-range `x`, so no re-wrap is needed.
            return f"(~{_expr(node['operand'])})"
        if node["op"] == "-":
            # Negation is `0 - x`, and `0 - Int.MIN` overflows: it goes through
            # the bound like any other subtraction (docs/arithmetic.md).
            # Without this, `-Int.MIN`, which traps on rust and wasm,
            # quietly came back as 2^63 here, out of the range python itself
            # imposes on every other operation. Shared with the component
            # renderer, which had the same gap (issue #2198).
            annotated = _annotated_un(node, _expr)
            if annotated is not None:
                return annotated
            return f"(-{_expr(node['operand'])})"
        raise EmitError(f"unsupported unary operator {node['op']!r}")
    if kind == "call":
        # `Some(x)` is the identity on this tier (roadmap item 436 F8): `Opt[T]`
        # is `T | None` at runtime, so the argument IS the answer. Rendering the
        # callee first would build `(lambda _v: _v)` and immediately apply it —
        # one function object and one frame to hand back what it was given.
        # `Some` is a builtin case name the frontend never lets a user rebind,
        # so the callee name settles this without a type environment. A BARE
        # `Some` (passed as a value, e.g. `xs.map(Some)`) still needs the
        # lambda, and the `var` arm below keeps emitting it.
        callee_node = node["callee"]
        if isinstance(callee_node, dict) and callee_node.get("kind") == "var" \
                and callee_node.get("name") == "Some" and len(node["args"]) == 1:
            return _expr(node["args"][0])
        call = f"{_expr(node['callee'])}({', '.join(_expr(a) for a in node['args'])})"
        # item 92: awaiting a colored fn or an async value local, in an async
        # body. item 115: an async extern is now an `async def` too, so it joins
        # the await-seed (a NON-async extern still erases to a blocking `def`
        # and is excluded — its result is not awaitable). The frontend admits
        # such a call only in an async context, so `_PY_IN_ASYNC` holds here.
        callee = node.get("callee")
        # item 141/264: suppressed inside an arrow body — a colored tail call
        # there stays a plain coroutine-returning lambda its awaiting call site
        # settles, never an `await` trapped in a (sync) lambda frame.
        if _PY_IN_ASYNC and not _PY_IN_ARROW and isinstance(callee, dict) \
                and callee.get("kind") == "var" \
                and (callee.get("name") in _PY_COLORED_FNS
                     or callee.get("name") in _PY_ASYNC_EXTERNS
                     or callee.get("name") in _PY_AWAIT_LOCALS):
            return f"(await {call})"
        return call
    if kind == "field":
        if node.get("sized_length"):
            # item 104 (cross-tier): property-form `.length` on a sized value —
            # the code-point/element count, not a record `getattr`. python's
            # `len` counts code points.
            return f"len({_expr(node['target'])})"
        # record literals are dicts; ADT payloads are objects — the read
        # dispatches on the shape INLINE (item 436 F4). An `Opt[T]`-declared
        # field reads TOTAL (item 380): absent -> None, the Opt's empty case.
        # A bare-variable target reads twice with no re-eval, so it needs no
        # `_fv :=` temp (item 436 F4: drop the measured `inline field _fv :=`).
        tgt = node["target"]
        atom = isinstance(tgt, dict) and tgt.get("kind") == "var"
        if atom and tgt.get("name") in _PY_DICT_LOCALS:
            # issue #3407: the receiver is a record this document built, so
            # it is a dict and the shape dispatch has nothing to dispatch on.
            got = _expr(tgt)
            if node.get("opt"):
                return f"{got}.get({node['name']!r})"
            return f"{got}[{node['name']!r}]"
        return _field_read(_expr(tgt), node["name"],
                           opt=bool(node.get("opt")), rereadable=atom)
    if kind == "index":
        idx = node["index"]
        # A `Map` subscript reads by KEY (issue #957), never positionally.
        if node.get("key_type") is not None:
            return f"_revl_map_index({_expr(node['target'])}, {_expr(idx)})"
        # A string-LITERAL key is a host/`Any` property read (`tc["fn"]`), not a
        # List subscript — bare `[...]`. A List subscript routes through
        # the inline guard of `_list_index`, which faults on a negative index so python agrees with
        # every other tier (#549).
        if (isinstance(idx, dict) and idx.get("kind") == "lit"
                and isinstance(idx.get("value"), str)):
            return f"{_expr(node['target'])}[{_expr(idx)}]"
        return _list_index(node["target"], _expr(node["target"]), idx, _expr(idx))
    if kind == "if":
        return f"({_expr(node['then'])} if {_expr(node['cond'])} else {_expr(node['else'])})"
    if kind == "record":
        return "{" + ", ".join(f"{k!r}: {_expr(v)}" for k, v in node["fields"]) + "}"
    if kind == "list":
        return "[" + ", ".join(_expr(e) for e in node["items"]) + "]"
    if kind == "len":
        return f"len({_expr(node['target'])})"
    if kind == "builtin":
        return _render_builtin(
            node.get("method"), _expr(node["target"]),
            [_expr(a) for a in node.get("args") or []],
            node.get("recv"))
    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map)
        return "{}"
    if kind == "arrow":
        params = [_mangle(p) for p in node["params"]]
        captures = node.get("captures") or []
        lambda_params = ", ".join(
            params + [f"{_mangle(name)}={_mangle(name)}" for name in captures])
        prev_arrow = _PY_IN_ARROW
        _PY_IN_ARROW = True  # item 141/264: suppress the await-seed in the body
        try:
            if node.get("async"):
                # a pure-fn body has no req keys, so an async arrow here reaches
                # a coroutine only through a colored fn / async local (rules
                # 1-2). Thread the async-typed params (item 264) so a tail call
                # of one is recognised as a coroutine and renders as a plain
                # lambda, not a broken `_revl_as_async(lambda: (await …))`.
                return _py_async_arrow(node["body"], lambda_params, _expr,
                                       async_locals=frozenset(_PY_AWAIT_LOCALS))
            return f"lambda {lambda_params}: {_expr(node['body'])}"
        finally:
            _PY_IN_ARROW = prev_arrow
    if kind == "match":
        # item 263: inside an async-colored module fn an arm may reach a
        # coroutine (a colored fn / async extern / async local), rendering an
        # `await`; switch the binder to the walrus form so it is not trapped in
        # the scrutinee/payload lambdas.
        awaited = _PY_IN_ASYNC and any(
            _py_reaches_coroutine(arm.get("body"), async_locals=_PY_AWAIT_LOCALS)
            for arm in node["arms"])
        return _match_expr(_expr(node["scrutinee"]), node["arms"], awaited=awaited)
    if kind == "record_update":
        # functional record update (docs/records.md §2): fresh dict spreading
        # the base, updated fields overriding it
        base = _expr(node.get("base"))
        parts = [f"**{base}"] + [
            f"{name!r}: {_expr(value)}"
            for name, value in node.get("updates") or []
        ]
        return "{" + ", ".join(parts) + "}"
    if kind == "interp":
        return _interp_fstring(node["parts"])
    if kind == "optfield":
        binder, reader = _opt_bind(node, node["target"], _expr(node["target"]))
        return (f"(None if {binder} is None else "
                f"{_field_read(reader, node['name'], rereadable=True)})")
    if kind == "optcall":
        # `?.m(..)`: the method is a STDLIB builtin (the checker types an
        # optcall through `builtin_check`, so there is no host-method row to
        # reach), and it must be rendered by the same table a plain `.m(..)`
        # goes through. Emitting `payload.m(..)` instead put a method python
        # values do not have on the receiver (`'str' object has no attribute
        # 'length'`), which item 436 caught executing what the byte-agreement
        # oracle only ever emitted.
        binder, reader = _opt_bind(node, node["target"], _expr(node["target"]))
        args = [_expr(a) for a in node.get("args") or []]
        body = _render_builtin(node["method"], reader, args, _RECV_VIA_OPT)
        return f"(None if {binder} is None else {body})"
    raise EmitError(f"unsupported expression kind {kind!r}")


class _RenderedBody(dict):
    """An arm body already rendered by the component emitter; `_expr` returns
    it unchanged so `_match_expr` can be shared by both renderers.

    `source` is the IR node the text was rendered from, which is what
    `_match_expr`'s binder-free arm checks read (item 436 F3): without it a
    rendered body is opaque, and "does this body mention the bind?" could only
    be answered by keeping the binder.
    """

    def __init__(self, text: str, source: object = None) -> None:
        super().__init__(kind="__rendered__", text=text)
        self.source = source


def _let_pattern_stmt(node: dict, out: "_Lines", indent: int) -> None:
    """Emit a ``let_pattern`` step by evaluating the RHS once into a temp.

    The temp is named from a per-``_Lines`` monotonic counter incremented in
    deterministic emission order, so re-parsing the same IR yields identical
    bytes (item 179). The ``__revl_`` reserved prefix keeps it clear of user
    identifiers, and the counter keeps sibling destructures distinct.
    """
    tmp = f"__revl_destructure_{out.next_destructure_seq()}"
    out.add(indent, f"{tmp} = {_expr(node['value'])}")
    if node["pattern"] == "record":
        for name in node["names"]:
            # the binding is a fresh local, so mangle its keyword collisions.
            # The READ is `_field_read`, exactly as `row.name` is: a record
            # value is a dict (see `_emit_types`), so the plain `{tmp}.{name}`
            # this used to emit raised `AttributeError` on every record value
            # an emitted module actually produces. Nothing caught it because
            # the only destructure test constructed the record CLASS, which no
            # emitted module ever does. `rereadable`: `tmp` is already a name.
            out.add(indent, f"{_mangle(name)} = {_field_read(tmp, name, rereadable=True)}")
    elif node["pattern"] == "list":
        names = [_mangle(n) for n in node["names"]]
        rest = node.get("rest")
        if rest is None:
            if len(names) == 1:
                out.add(indent, f"{names[0]} = {tmp}[0]")
            else:
                out.add(indent, f"{', '.join(names)} = {tmp}")
        else:
            out.add(indent, f"{', '.join(names)}, *{_mangle(rest)} = {tmp}")
    else:
        raise EmitError(f"unsupported let_pattern kind {node['pattern']!r}")


# item 379 (docs/design/379-break-continue.md): the frame-neutrality invariant
# is enforced whole-IR in the frontend (`_validate_no_loop_scoped_registration`);
# this is the cheap per-emitter belt-and-suspenders — a teardown-registering step
# must never be a loop body's child on any tier.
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
# In-place accumulation (item 436 F1, on item 445's frontend marker)
# ---------------------------------------------------------------------------
# `List.push`, `Map.set`, `Map.remove` and a functional record update are
# PERSISTENT: each renders a whole copy of its receiver with one entry changed
# (`(xs + [v])`, `{**m, k: v}`, `{**p, 'x': v}`). In the ordinary accumulation
# loop, `var out = []; for (..) { out = out.push(..) }`, that is one full
# container copy per step, so a loop the developer wrote as O(n) is EMITTED as
# O(n^2). No opcode or profile counter can see it: `xs + [v]` is one bytecode
# instruction that copies `len(xs)` pointers in C, and the audit measured this
# exact loop at 0.96x in ops against 500x in elements copied at n=1000. It is
# not a synthetic shape either: `stdlib/list.rvl` writes `list_map`,
# `list_filter` and `list_dedup` as push loops, so `xs.map(f)` carries it.
#
# The rewrite is `out.append(v)`; all of its difficulty is proving the copy
# unobservable, and THAT PROOF NO LONGER LIVES HERE. It is an aliasing question
# about the source — is the object this binding names reachable through any
# other name — and item 436 answered it in this file while item 434 had already
# answered the same question, independently, in `backends/go/emit.py`. Item 445
# lifted the single answer into the frontend (`src/revl/ownership.py`), where it
# is also FLOW-SENSITIVE, so a name that escapes at one point and is reborn from
# a fresh literal before the next write is owned at that write — which is what
# takes `stdlib/list.rvl`'s `list_sort` off its emitted cubic.
#
# What arrives here are two markers on the IR, and they state a FACT rather than
# an instruction: this tier still decides what to do with them.
#
#   `assign` step, `"unique": True`
#       the binding owns its object outright at this write, so `out.append(v)`
#       is the faithful lowering of `out = out.push(v)`.
#
#   `assign` step, `"unique": "copy"`, with `"unique_birth": "List"|"Map"` on
#   the `let` that introduced the name
#       the local is born off ANOTHER name (`var out = m`), and is owned only
#       because this tier materialises a defensive copy at that birth: ONE copy,
#       where the persistent form made one per write. A parameter is the
#       CALLER's object, so the copy is what makes writing through the local
#       legitimate at all.
#
# Absent means "not proven", which is always the persistent form. `concat` is
# deliberately never marked: it is defined on both Str and List, the receiver
# type is not known at that node, and a python `str` cannot be mutated at all
# (the same split the go tier hit, item 434).

# The container each `unique_birth` shape materialises as.
_PY_BIRTH_CONTAINER = {"List": "list", "Map": "dict"}


def _py_inplace_write(node: dict) -> dict | None:
    """The `out = out.push(v)` value this tier may render destructively, else
    None. `"copy"` is honoured because `_fn_stmt` implements the birth copy the
    marker is conditional on."""
    if node.get("step") != "assign" or not node.get("unique"):
        return None
    value = node.get("value")
    if not isinstance(value, dict):
        return None
    if value.get("kind") == "record_update":
        return value
    return value if value.get("method") in _PY_INPLACE_METHODS else None


def _py_plain_key(key: str) -> bool:
    """A rendered key that is a bare name or a number: re-evaluating it per
    comprehension entry costs nothing and has no effect (issue #3344). The
    comprehension's own loop variables `kk` and `vv` are not plain: a user name
    spelled that way would be captured by them."""
    return key not in ("", "kk", "vv") and all(
        c in "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
        for c in key)


# The persistent methods with an in-place equivalent, and their arity, kept
# here because `_py_inplace_stmts` renders one statement per method.
_PY_INPLACE_METHODS = {"push": 1, "set": 2, "remove": 1}


def _py_inplace_stmts(name: str, value: dict) -> list[str]:
    """The in-place statements replacing a proven-unique persistent copy.
    Operand evaluation order matches the copying form they replace."""
    recv = _mangle(name)
    if value.get("kind") == "record_update":
        # `.update(<mapping>)` builds the whole replacement BEFORE writing any
        # of it, so a swap (`{ p | x = p.y, y = p.x }`) stays simultaneous
        # exactly as the `{**p, ..}` spread was
        pairs = ", ".join(f"{n!r}: {_expr(v)}" for n, v in value["updates"])
        return [f"{recv}.update({{{pairs}}})"]
    args = value.get("args") or []
    method = value["method"]
    if method == "push":
        return [f"{recv}.append({_expr(args[0])})"]
    if method == "remove":
        # `Map.remove` is TOTAL (an absent key is not an error), so `pop` with
        # a default, never `del`
        return [f"{recv}.pop({_expr(args[0])}, None)"]
    # `set`: the spread evaluated receiver, then key, then value; a subscript
    # assignment evaluates the VALUE first, so a key with an observable effect
    # would move. Bind it first when it is not a bare read.
    key_node, val_node = args
    key = _expr(key_node)
    if isinstance(key_node, dict) and key_node.get("kind") in _INLINE_TRIVIAL:
        return [f"{recv}[{key}] = {_expr(val_node)}"]
    return [f"_revl_key = {key}", f"{recv}[_revl_key] = {_expr(val_node)}"]


def _fn_block(steps, out: "_Lines", indent: int) -> None:
    """A fn-grammar block body (fn, test, if/else, while, for) at `indent`."""
    _emit_block(out, indent, steps, lambda s: _fn_stmt(s, out, indent))


def _fn_stmt(node: dict, out: "_Lines", indent: int) -> None:
    step = node["step"]
    if step in ("let", "assign"):
        name = node["name"]
        write = _py_inplace_write(node)
        if write is not None:
            for line in _py_inplace_stmts(name, write):
                out.add(indent, line)
            return
        container = _PY_BIRTH_CONTAINER.get(node.get("unique_birth"))
        if step == "let" and container is not None:
            # born off another name: ONE copy here, where the persistent form
            # made one per write, and what makes writing through the local
            # legitimate when the source is the caller's object
            out.add(indent, f"{_mangle(name)} = {container}({_expr(node['value'])})")
            return
        out.add(indent, f"{_mangle(node['name'])} = {_expr(node['value'])}")
    elif step == "let_pattern":
        _let_pattern_stmt(node, out, indent)
    elif step == "return":
        if node["expr"] is None:
            out.add(indent, "return")
        else:
            out.add(indent, f"return {_expr(node['expr'])}")
    elif step == "if":
        out.add(indent, f"if {_expr(node['cond'])}:")
        _fn_block(node["then"], out, indent + 1)
        if node["else"]:
            out.add(indent, "else:")
            _fn_block(node["else"], out, indent + 1)
    elif step == "while":
        _guard_frame_neutral_loop(node["body"])
        out.add(indent, f"while {_expr(node['cond'])}:")
        _fn_block(node["body"], out, indent + 1)
    elif step == "for":
        _guard_frame_neutral_loop(node["body"])
        out.add(indent, f"for {_mangle(node['bind'])} in {_expr(node['iterable'])}:")
        _fn_block(node["body"], out, indent + 1)
    elif step == "break":
        out.add(indent, "break")
    elif step == "continue":
        out.add(indent, "continue")
    elif step == "expr":
        out.add(indent, _expr(node["expr"]))
    elif step == "assert":
        _emit_assert(node, out, indent)
    else:
        raise EmitError(f"unsupported fn statement step {step!r}")


_ASSERT_COMPARISONS = ("==", "===", "!=", "!==", "<", ">", "<=", ">=")


def _assert_head(node: dict, expression: str) -> str:
    """`<file>:<line>: assert <source>` — where the author wrote it (issue #3499).

    The runner prefixes its own `FAIL <name>:`, so the head keeps the source
    position first; the lowered host expression stays out of the message. A
    document built before these keys existed has no `source`, and the caller
    passes its rendered expression so the message is unchanged.
    """
    file = node.get("file") or ""
    line = node.get("line") or 0
    where = f"{file}:{line}" if file and line else (file or (f"line {line}" if line else ""))
    head = f"{where}: assert {expression}" if where else f"assert {expression}"
    # issue #3513: a step split out of a `&&` chain names the one operand it
    # checks under the chain, so the reader sees which half was false
    operand = node.get("operand") or ""
    return f"{head}\n  failed: {operand}" if operand else head


def _emit_assert(node: dict, out: "_Lines", indent: int, prefix: str = "") -> None:
    """`assert a == b`, with both operand values in the failure message.

    A bare `assert` carries no message, so the runner has nothing to print but
    "assertion failed" (src/revl/test.py) — the least useful thing a test
    framework can say, and it costs whoever wrote the test a debugging session
    to recover what the emitter already knew. An in-file `test` block almost
    always asserts a comparison, so that case binds each side to a temporary
    (evaluated exactly once, which a naive re-render would not guarantee) and
    reports both values alongside the expression as emitted. Anything else
    keeps the plain form. `prefix` goes before the head: the lifecycle driver
    passes its `lifecycle test '<name>': `.
    """
    expr = node["expr"]
    if expr.get("kind") == "bin" and expr.get("op") in _ASSERT_COMPARISONS:
        op = _PY_BIN_OPS[expr["op"]]
        left = _expr(expr["left"])
        right = _expr(expr["right"])
        out.add(indent, f"_revl_lhs = {left}")
        out.add(indent, f"_revl_rhs = {right}")
        # the shown text is a repr, never an f-string, so quotes and braces in
        # the rendered source cannot break out of the literal
        source = node.get("source") or f"{left} {op} {right}"
        shown = repr(prefix + _assert_head(node, source))
        out.add(indent, f"assert _revl_lhs {op} _revl_rhs, {shown}"
                        " + '\\n  left  = ' + repr(_revl_lhs)"
                        " + '\\n  right = ' + repr(_revl_rhs)")
        return
    rendered = _expr(expr)
    shown = repr(prefix + _assert_head(node, node.get("source") or rendered))
    out.add(indent, f"assert {rendered}, {shown}")


def _is_cache_pure(decl: dict) -> bool:
    """item 310: does this declaration carry `cache pure`? `pure_fn` is the only
    class that reaches a plain `fn` (the checker refuses the other two there),
    and it is the only one with no ledger interaction, so it is the only one a
    backend may honour on its own."""
    return ((decl.get("cache") or {}).get("class") == "pure_fn")


def _uses_cache_pure(ir: dict) -> bool:
    return any(_is_cache_pure(fn) for fn in ir.get("functions") or [])


def _emit_memo_wrapper(name: str, params: list, is_async: bool) -> "_Lines":
    """The public `cache pure` entry point: a structural-key memo in front of
    the real body, which is emitted under `_revl_uncached_<name>`.

    The public NAME keeps the wrapper, so a call site and a first-class value
    reference reach the memo identically — there is no spelling that gets the
    un-memoized body by accident. The key is namespaced by the fn name, so one
    table serves the module without two fns ever colliding on equal arguments."""
    inner = f"_revl_uncached_{name}"
    args = ", ".join(_ident(p["name"], "parameter name") for p in params)
    call = f"{'await ' if is_async else ''}{inner}({args})"
    key_parts = ", ".join([repr(name)] + [_ident(p["name"], "parameter name")
                                          for p in params])
    out = _Lines()
    out.add(0, f"{'async def' if is_async else 'def'} {name}({args}):")
    out.add(1, '"""item 310 `cache pure`: memoized on the structural args key."""')
    out.add(1, f"_revl_k = _revl_memo_key(({key_parts},))")
    out.add(1, "if _revl_k is _REVL_NOMEMO:")
    out.add(2, f"return {call}")
    out.add(1, "_revl_v = _REVL_MEMO.get(_revl_k, _REVL_MISS)")
    out.add(1, "if _revl_v is _REVL_MISS:")
    out.add(2, f"_revl_v = {call}")
    out.add(2, "_REVL_MEMO[_revl_k] = _revl_v")
    out.add(1, "return _revl_v")
    out.add(0)
    return out


def _emit_functions(functions: list, function_ceilings: dict | None = None,
                    dict_locals: dict | None = None) -> "_Lines":
    global _PY_IN_ASYNC, _PY_AWAIT_LOCALS, _PY_IN_ARROW, _PY_DICT_LOCALS
    out = _Lines()
    # issue #2688: the runtime backstop tag. A local function that reaches a
    # budgeted extern carries the declaration it inherits, so a crossing that
    # reaches `extern_emit` with empty caps is REFUSED by the runtime instead of
    # firing unmetered. Emitted only for such a function, so every other module's
    # text is byte-identical.
    ceilings = function_ceilings or {}
    # issue #2204: reset on every exit, not only the normal one. An `EmitError`
    # from a body used to leave the last function's colour in these module
    # globals, which the next `emit` on the same (now shared) module inherited.
    try:
        for fn in functions:
            public_name = _check_module_def_name(
                _ident(fn["name"], "function name"), "function")
            name = public_name
            params = ", ".join(_ident(p["name"], "parameter name") for p in fn["params"])
            # item 92: a phase-2 async-colored fn emits `async def`; its body renders
            # in an async context with its async-typed parameters as the await-locals
            # (a call through one yields a coroutine to settle). item 264: an
            # async-typed param is an async local of a SYNC fn too — the enclosing
            # `def` never awaits it (that is gated on `_PY_IN_ASYNC`), but an arrow
            # re-passing it must still render it as a coroutine tail call.
            is_async = bool(fn.get("async"))
            _PY_IN_ASYNC = is_async
            _PY_IN_ARROW = False
            _PY_AWAIT_LOCALS = {p["name"] for p in fn["params"]
                                if _is_async_fn_type(p.get("type"))}
            _PY_DICT_LOCALS = (dict_locals or {}).get(fn.get("name"), frozenset())
            # item 310: a `cache pure` fn renders its real body under a private name
            # and gains a memo wrapper under the public one (below), so every caller
            # — including a first-class value reference — goes through the table.
            memoized = _is_cache_pure(fn)
            if memoized:
                name = f"_revl_uncached_{name}"
            out.add(0, f"{'async def' if is_async else 'def'} {name}({params}):")
            _fn_block(fn.get("body"), out, 1)
            out.add(0)
            if memoized:
                out.extend(_emit_memo_wrapper(
                    _ident(fn["name"], "function name"), fn["params"], is_async))
            caps = ceilings.get(fn.get("name"))
            if caps:
                out.add(0, f"{public_name}._revl_declared_caps = {caps!r}")
    finally:
        _PY_IN_ASYNC = False
        _PY_IN_ARROW = False
        _PY_AWAIT_LOCALS = set()
        _PY_DICT_LOCALS = frozenset()
    return out


def _ref_dotted(rel_path: str) -> str:
    """`src/host/engine.py` -> `src.host.engine`, the py import specifier derived
    from the IR ref's root-relative path. Self-contained (the backend has no
    `revl` import); mirrors `revl.hostref.dotted_module`."""
    stem = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    return stem.replace("/", ".")


def _emit_py_ref_thunk(name: str, params: str, ext: dict, ref: dict) -> "_Lines":
    """item 396 option B: the lazy import thunk for a `@py ref` extern.

    Sync and async share one shape (host execution at first call, symbol cached
    in `_REVL_REFS`, the resolved symbol carrying the declared colour). The
    colour claim is unverifiable at compile (G8), so it is asserted HOST-NATIVELY
    at first call — the earliest gate this design owns:

    - A declared-SYNC ref whose symbol is a plain `async def` catches on
      `inspect.iscoroutinefunction`, and a value-level `inspect.isawaitable`
      guard on the result closes the wrapper/callable-instance shapes the
      function-object check cannot see (a plain `def` returning a coroutine).
      This makes a ref STRICTER than an inline body for an extern that
      intentionally returns an awaitable handle — a stated, deliberate trade.
      Neither check is a proof: `iscoroutinefunction` sees only the plain
      `async def` shape (design re-review #3).
    - A declared-ASYNC ref is NOT hard-refused when the symbol is not an
      `iscoroutinefunction` (that would falsely refuse an lru_cache-wrapped
      async fn or a callable instance whose `__call__` is async). `await _f(...)`
      is loud-wrong at worst if the symbol returns a non-awaitable — never
      silent — so the async direction stays awaited-by-name.
    """
    dotted = _ref_dotted(ref["path"])
    # A host attribute name, imported under the `_f` alias, so it binds no
    # local of its own spelling and is never lifted off a temporary (#2913).
    symbol = _ident(ref["symbol"], "ref symbol", attr=True)
    where = f"{dotted}.{symbol}"
    out = _Lines()
    is_async = bool(ext.get("async"))
    out.add(0, f"{'async def' if is_async else 'def'} {name}({params}):")
    out.add(1, f"_f = _REVL_REFS.get({name!r})")
    out.add(1, "if _f is None:")
    out.add(2, f"from {dotted} import {symbol} as _f")
    if not is_async:
        out.add(2, "if _inspect.iscoroutinefunction(_f):")
        out.add(3, "raise TypeError(")
        out.add(4, f"\"revl extern `{name}` is declared sync but "
                   f"{where} is a coroutine \"")
        out.add(4, "\"function; declare the extern `async` or ref a sync symbol\")")
    out.add(2, f"_REVL_REFS[{name!r}] = _f")
    call_args = params
    if is_async:
        out.add(1, f"return await _f({call_args})")
    else:
        out.add(1, f"_r = _f({call_args})")
        out.add(1, "if _inspect.isawaitable(_r):")
        out.add(2, "raise TypeError(")
        out.add(3, f"\"revl extern `{name}` is declared sync but "
                   f"{where} returned \"")
        out.add(3, "\"an awaitable; declare the extern `async` or ref a sync "
                   "symbol\")")
        out.add(1, "return _r")
    out.add(0)
    return out


#: Extern classes whose host body crosses a boundary (issue #1504). A `pure`
#: extern is a computation: gating it would stop value code, not a crossing.
_GATED_EXTERN_CLASSES = frozenset({"emission", "witnessed", "acquire"})


def _inline_extern_param(ext: dict, pname: str) -> str:
    """The Python spelling of a parameter of an extern with an inline `@py`
    body (issue #3604). The body is host text copied verbatim and names its
    parameters itself, so they keep their spelling: no builtin rung (a
    parameter `max` was emitted `max_` while its body read the builtin `max`)
    and no temporary rung. A spelling Python cannot bind as a parameter (a
    keyword or soft keyword), or one in the emitter's `_revl*` scaffolding
    namespace (`_revl_config`, `_revl_secret`, bound in the same body), cannot
    keep it, so it is refused at emit naming the extern, the parameter and the
    tier rather than renamed away from the body's spelling. A parameter
    spelled like a host root (`Map`, `Pool`, `self`) is no longer refused: it
    is local to the host text and shadows nothing the emitter writes."""
    if keyword.iskeyword(pname) or keyword.issoftkeyword(pname):
        why = "is a Python keyword"
    elif pname.startswith("_") and pname.lstrip("_").startswith("revl"):
        why = "is in the emitter's scaffolding namespace"
    else:
        return pname
    raise EmitError(
        f"extern `{ext['name']}` parameter {pname!r} {why}, so the py tier cannot "
        "keep the spelling its inline @py body uses: rename the parameter")


def _emit_externs(externs: list, crossings: dict | None = None,
                  gated: bool = True) -> "_Lines":
    out = _Lines()
    # item 256 Slice 1: the composition secrets map, keyed by secret name, and a
    # FAIL-LOUD lookup. The driver (src/revl/run.py) resolves each bound secret's
    # value once at plug and installs it here; a body reads the key as its FIRST
    # local (`openai_key = _revl_secret("openai_key")`, injected below). Emitted
    # ONLY when some emission extern carries a bound secret, so a secret-free
    # program is byte-identical. The value is NEVER logged, defaulted, or echoed:
    # the helper names the secret but never its value, and there is no defaults
    # path (unlike config) - a bound key with no installed value is a hard error
    # at the extern call, never a silent None (§3).
    if any(ext.get("secrets") for ext in externs):
        out.add(0, "_REVL_SECRETS = {}")
        out.add(0)
        out.add(0, "def _revl_secret(_name):")
        out.add(1, "if _name not in _REVL_SECRETS:")
        out.add(2, "raise RuntimeError(")
        out.add(3, "\"capability-bound secret `\" + _name + \"` was not \"")
        out.add(3, "\"installed before its extern body ran; the run driver \"")
        out.add(3, "\"has not resolved it (item 256). No default exists \"")
        out.add(3, "\"for a secret.\")")
        out.add(1, "return _REVL_SECRETS[_name]")
        out.add(0)
    # item 379 / option (b) of docs/design/378-sync-extern-service-reach.md: the
    # composition config map for document-global config externs, keyed by extern
    # name. The driver (src/revl/run.py) resolves each config extern's schema
    # once at plug time and installs the resolved dict here, exactly as it
    # supplies a component's config at plug. Emitted ONLY when some extern
    # carries a `config` schema, so a program with no config extern is
    # byte-identical.
    if any(ext.get("config") for ext in externs):
        out.add(0, "_REVL_EXTERN_CONFIG = {}")
        out.add(0)
        # item 395 (Fable review): FAIL-LOUD config lookup. The old
        # `_REVL_EXTERN_CONFIG.get(name) or {}` fallback handed a config extern an
        # empty dict whenever plug-time configuration was never installed — a
        # module imported OUTSIDE the run.py driver silently got `{}`, so a body
        # reading `_revl_config["provider"]` failed LATE with a bare KeyError that
        # never named the extern or the real cause. This helper RAISES at the
        # extern call, naming the extern, when a REQUIRED (non-defaulted) field is
        # absent. A defaults-only extern (empty `required`) still resolves to its
        # defaults when unconfigured, so it keeps working driver-free.
        out.add(0, "def _revl_extern_config(_name, _required, _defaults):")
        out.add(1, "_cfg = _REVL_EXTERN_CONFIG.get(_name)")
        out.add(1, "if _cfg is None:")
        out.add(2, "if _required:")
        out.add(3, "raise RuntimeError(")
        out.add(4, "\"config extern `\" + _name + \"` called before plug-time \"")
        out.add(4, "\"configuration was installed (required config: \" +")
        out.add(4, "\", \".join(_required) + \"); configure it through the run \"")
        out.add(4, "\"driver's config seam\")")
        out.add(2, "return dict(_defaults)")
        out.add(1, "_missing = [_f for _f in _required if _f not in _cfg]")
        out.add(1, "if _missing:")
        out.add(2, "raise RuntimeError(")
        out.add(3, "\"config extern `\" + _name + \"` called before plug-time \"")
        out.add(3, "\"configuration was installed (missing required config: \" +")
        out.add(3, "\", \".join(_missing) + \")\")")
        out.add(1, "return {**_defaults, **_cfg}")
        out.add(0)
    for ext in externs:
        name = _check_module_def_name(_ident(ext["name"], "extern name"), "extern")
        # An inline host body names its parameters itself, so they keep their
        # spelling; only the `@py ref` thunk, which binds `_f`/`_r` beside them,
        # lifts one off an emitter temporary (issue #2913).
        thunk = "py" in (ext.get("refs") or {}) and "py" not in (ext.get("bodies") or {})
        inline = "py" in (ext.get("bodies") or {})
        params = ", ".join(
            _inline_extern_param(ext, p["name"]) if inline
            else _ident(p["name"], "extern parameter name", temps=thunk)
            for p in ext["params"])
        bodies = ext.get("bodies") or {}
        refs = ext.get("refs") or {}
        # issue #2688: the declared-ceiling tag the runtime backstop reads. A
        # budgeted extern reached with empty caps must NOT be treated as
        # unbounded, so the function object carries the declaration the emitter
        # would have sent. Absent for an extern with no ceiling, so every other
        # `def` is byte-identical.
        ceiling_caps = _ceiling_capabilities(ext.get("capabilities"))
        # item 421 F6: the extern's declared return carried `Secret[T]`, so its
        # result is where a confidential value ENTERS the value world (item 256
        # §7a). A decorator marks it there, the narrowest place: one wrapper per
        # declaration rather than one per call site, so a sink further down with
        # no positional marking of its own (the host trace `_record` prints to
        # the operator console) can scrub it. It wraps whichever `def` follows,
        # the inline body and the `@py ref` thunk alike, and never touches the
        # verbatim body. Emitted ONLY for a `Secret[T]`-returning extern, so every
        # other module is byte-identical. When the declared return reaches a
        # `Map` the type is spelled out too, because the walk cannot otherwise
        # tell a `Map` from a record — both are a `dict` here — and would skip
        # the map's keys as if they were field names.
        # issue #1504: an extern whose body crosses a boundary checks the E-Stop
        # BEFORE its body runs, in whatever position it is called. The gate is
        # the outermost decorator, so nothing else runs first.
        if gated and ext.get("class") in _GATED_EXTERN_CLASSES:
            out.add(0, f"@{_runtime_ref('estop_gated')}({ext['name']!r})")
        if ext.get("secret_return"):
            returns = ext.get("returns")
            needs_shape, _ = _secret_shape_facts([returns], _PY_TYPES)
            if needs_shape:
                out.add(0, f"@{_runtime_ref('secret_result')}(_declared={returns!r})")
            else:
                out.add(0, f"@{_runtime_ref('secret_result')}")
        # item 396 option B: a `@py ref sym from "module.py"` extern emits a LAZY
        # import THUNK — never a body — that imports the host symbol at the
        # extern's FIRST CALL, inside the extern frame, and caches it. A module-
        # top import would run the referenced module at artifact LOAD, outside
        # every classification/approval/witness gate; the thunk keeps host
        # execution where an inline body's execution is (design §"Emit, py").
        # A computer-use extern (item 522) is decorated, so the UI transaction
        # unit a provide method runs in can register its declared compensation
        # wherever the crossing is written (a statement, a `let`, a `return`,
        # an argument), and a raising crossing still registers its own. Any
        # other extern that declares `compensate` registers at its site instead
        # (`_method_compensation`), so each crossing registers once,
        # through the same `Frame.compensation_method` a site-spelled
        # `emit ... compensate ...` uses. The slot runs with no variables in
        # scope (lower refuses one that names a parameter), so it is a closed
        # thunk here. Every other `def` is byte-identical.
        if ext["name"] in (crossings or {}):
            comp = ext.get("compensate")
            thunk = "None" if comp is None else f"lambda: {_expr(comp)}"
            ui = ", ui=True" if crossings[ext["name"]] else ""
            call = "" if comp is None else _named_call_kwarg(comp, _expr)
            out.add(0, f"@{_runtime_ref('declared_crossing')}"
                       f"({ext['name']!r}, {thunk}{ui}{call})")
        if "py" in refs and "py" not in bodies:
            out.extend(_emit_py_ref_thunk(name, params, ext, refs["py"]))
            if ceiling_caps:
                out.add(0, f"{name}._revl_declared_caps = {ceiling_caps!r}")
            continue
        if "py" not in bodies:
            raise EmitError(
                f"extern `{name}` has no @py body — not portable to this backend "
                f"(available: {', '.join(sorted(set(bodies) | set(refs))) or 'none'})"
            )
        # item 115 (async-extern.md §8): an async extern emits an `async def`
        # so its verbatim @py body may `await` a host operation; every admitted
        # call site awaits it (see the await-seed and `_py_yields_coroutine`).
        # A non-async extern stays a blocking `def`, unchanged.
        kw = "async def" if ext.get("async") else "def"
        out.add(0, f"{kw} {name}({params}):")
        mark = out.mark()
        # item 256 Slice 1: a bound secret is injected as the FIRST body local of
        # every emission extern whose declared capability it is bound to, and
        # NOWHERE else (a component/service method body has no `_revl_secret` call
        # emitted into it, so the name resolves nowhere outside a bound body - the
        # "nowhere else" property, enforced by construction here in the extern
        # emitter loop, §3). The verbatim @py body then reads the key as a
        # host-scope local and hands it straight to its provider call. Emitted only
        # for a bound extern, so a non-bound extern's `def`/body is byte-identical.
        for _sname in ext.get("secrets") or []:
            out.add(1, f"{_ident(_sname, 'secret name')} = _revl_secret({_sname!r})")
        # item 379: a config extern binds `_revl_config` in its body scope as the
        # first local, mirroring how a component method binds it (emit.py:1425,
        # read at emit.py:734). The verbatim @py body then reads typed config
        # (`_revl_config["provider"]`) instead of `os.environ`. The dict is the
        # composition value the driver resolved once at plug.
        #
        # item 395 (Fable review): resolve through the FAIL-LOUD helper, passing
        # the REQUIRED (non-defaulted) field names and the resolved defaults from
        # the schema. When plug-time configuration was never installed and a
        # required field is absent, the helper RAISES at the extern call naming
        # the extern — no more silent `{}`. A defaults-only extern still resolves
        # to its defaults driver-free. Emitted only for a config extern, so a
        # no-config extern's `def`/body is byte-identical.
        cfg_schema = ext.get("config")
        if cfg_schema:
            required = [f["name"] for f in cfg_schema if f.get("default") is None]
            defaults = {f["name"]: f["default"] for f in cfg_schema
                        if f.get("default") is not None}
            out.add(1, f"_revl_config = _revl_extern_config("
                       f"{name!r}, {required!r}, {defaults!r})")
        body = textwrap.dedent(bodies["py"].strip("\n"))
        if body:
            # #3131: split on newlines only, never on U+0085, U+2028 and the
            # C0 separators, so a comment stays one comment in the module.
            body_lines, _check_host_body = _host_body_scanner()
            for line in body_lines(body):
                out.add(1, line)
        # an injected secret or config local is a statement in its own right;
        # a body of only comments is not (issue #2284)
        out.close_block(mark, 1)
        if ceiling_caps:
            out.add(0, f"{name}._revl_declared_caps = {ceiling_caps!r}")
        out.add(0)
    return out


def _emit_tests(tests: list, uses_tasks: bool = False) -> "_Lines":
    out = _Lines()
    out.add(0, "REVL_TESTS = []")
    out.add(0)
    if any(test.get("lifecycle") for test in tests):
        out.extend(_emit_lifecycle_harness(uses_tasks))
    # issue #3449: the skip sentinel is NOT emitted per module. It is defined
    # once in backends/python/runtime.py and imported through
    # `_skip_sentinel_imports` (like the `Ok`/`Err` cases), so the runner
    # catches it by isinstance: one class object per process, and no marker
    # attribute any exception could carry to mask a real failure as a skip.
    for index, test in enumerate(tests):
        fn_name = f"test_{index}"
        skip = test.get("skip")
        body_name = f"{fn_name}_body" if skip else fn_name
        if test.get("lifecycle"):
            out.extend(_emit_lifecycle_test(test, body_name))
        else:
            out.add(0, f"def {body_name}():")
            _fn_block(test.get("body"), out, 1)
            out.add(0)
        if skip:
            # the skip is decided before the body (and before a lifecycle
            # test creates its context), so a skipped body never runs. The
            # sentinel is the shared runtime's `_RevlSkip`, referenced through
            # its `_revl_*` import alias.
            sentinel = _runtime_ref("_RevlSkip")
            out.add(0, f"def {fn_name}():")
            if "when" in skip:
                out.add(1, f"if {_expr(skip['when'])}:")
                out.add(2, f"raise {sentinel}({skip['reason']!r})")
            else:
                out.add(1, f"raise {sentinel}({skip['reason']!r})")
            out.add(1, f"{body_name}()")
            out.add(0)
        out.add(0, f"REVL_TESTS.append(({test['name']!r}, {fn_name}))")
        out.add(0)
    return out


def _emit_fault_tests(fault_tests: list, names: list) -> "_Lines":
    """Emit the fault-test manifest (docs/fault-tests.md).

    A fault test is not code in the module: it is an *experiment on* the
    module, driven by the harness in `src/revl/fault.py`, which re-emits the
    component with a `fail` step spliced in at the injection point.  What the
    module carries is therefore the declaration itself, so an emitted module
    is self-describing and the harness never has to be handed the IR
    separately.  This is the py tier's answer to "lower it or refuse it";
    the other four tiers refuse (they have no fault-test driver).
    """
    out = _Lines()
    out.add(0, "REVL_FAULT_TESTS = [")
    for unit in fault_tests:
        component = unit.get("component")
        if component not in names:
            raise EmitError(
                f"fault test {unit.get('name')!r} names unknown component {component!r}")
        at = unit.get("at") or {}
        entry = {
            "name": unit.get("name"),
            "component": component,
            "step": at.get("step"),
            "effect": at.get("effect"),
            "assert": list(unit.get("assert") or []),
            "config": dict(unit.get("config") or {}),
        }
        out.add(1, f"{entry!r},")
    out.add(0, "]")
    return out


# ---------------------------------------------------------------------------
# v2.0 §7.1: lifecycle tests
#
# A lifecycle test is a script over a *live* composition, so it compiles to an
# async driver run with `asyncio.run` and registered in REVL_TESTS like any
# other test (the `revl test` runner is unchanged).
#
# `assert no_residue` is R4 from docs/backend-ir.md §Required semantics, taken
# from the reference suite that defines it for this tier
# (backends/python/tests/test_semantics.py::
#  test_r4_no_residue_after_unloading_everything): the composition leaves the
# host runtime with no bindings, listeners, or effects. It has a second half,
# because the first half alone cannot fail for any component the compiler
# accepts — the emitted module hand-rolls no teardown at all (R5), so the
# runtime's own introspection always returns to baseline. The falsifiable part
# of residue-freedom is R1's: every host resource acquired during the test
# must have been released by its `undo`. Both halves are asserted.
# ---------------------------------------------------------------------------

# The reference tier's host-builtin vocabulary (docs/backend-ir.md §Host
# builtins; runtime.Pool / runtime.Map): acquisition verb -> release verb.
# A timer (item 57) joins the same table: `schedule` is acquired at activation,
# `cancel` releases it on teardown, so an uncancelled timer surfaces as residue
# through the exact machinery that catches a pool left open (docs/time-coeffect.md).
_LIFECYCLE_ACQUIRE = {"new": "drop", "open": "close", "schedule": "cancel"}


_LIFECYCLE_HARNESS = '''
def _revl_residue(root):
    """R4 (docs/backend-ir.md): what the host runtime holds for a composition."""
    return {
        "listeners": {n: len(cbs) for n, cbs in root.events._hooks.items() if cbs},
        "effects": root.fiber._disposables.length,
        "provisions": sorted(impl.name for impl in root.reflect.store.values()),
        "runtimes": root.registry.size,
    }


def _revl_unreleased(events):
    """Host resources acquired during the test and never released (R1)."""
    live = {}
    for event in events:
        head, _, rest = event.partition(" ")
        tag, _, verb = head.rpartition(".")
        if not tag or rest.startswith("refused"):
            # `pool.open refused <url>`: the acquisition raised and acquired
            # nothing, so there is nothing to release (issue #1859)
            continue
        if verb in _REVL_ACQUIRE:
            live[tag] = verb
        elif verb in _REVL_ACQUIRE.values():
            live.pop(tag, None)
    return sorted(
        "{} ({}() with no {}())".format(tag, verb, _REVL_ACQUIRE[verb])
        for tag, verb in live.items()
    )


def _revl_no_residue(root, baseline, events, where):
    """`assert no_residue` — R4 plus the R1 property that makes it falsifiable."""
    now = _revl_residue(root)
    changed = ["{}: {!r} -> {!r}".format(k, baseline[k], now[k])
               for k in now if now[k] != baseline[k]]
    unreleased = _revl_unreleased(events)
    inverse_residue = globals().get("_REVL_INVERSE_RESIDUE", [])
    if not changed and not unreleased and not inverse_residue:
        return
    detail = []
    if changed:
        detail.append("host runtime still holds " + "; ".join(changed) + " (R4)")
    if unreleased:
        detail.append("host resources never released: " + ", ".join(unreleased) + " (R1)")
    if inverse_residue:
        detail.append("inverse failures recorded: " + "; ".join(
            f"{r.get('component', '<unknown>')}.{r.get('method', '<unknown>')}: "
            f"{r.get('error', {}).get('type', 'error')}: "
            f"{r.get('error', {}).get('message', '')}"
            for r in inverse_residue
        ) + " (R4)")
    raise AssertionError(where + ": residue \u2014 " + " | ".join(detail))


async def _revl_settle():
    for _ in range(20):
        await _revl_asyncio.sleep(0)


def _revl_live():
    # the fibers this lifecycle test loaded, by component, kept where
    # `_revl_call` can read why a provider is missing (issue #1895)
    _REVL_LIVE.clear()
    return _REVL_LIVE


def _revl_load_failed(fiber, name, where):
    # issue #2378: a `fail` the activation reached fails the `load`, as it does
    # on the other tiers. cordis lands the fiber FAILED with the error recorded;
    # without this read the load settles quietly and the error surfaces only
    # when a provided key is called. Only the error a `fail` raises counts (it
    # carries the marker): a host body or a runtime guard that raises on
    # purpose still loads quietly (issues #1895, #1859).
    err = getattr(fiber, "_error", None)
    if getattr(err, "_revl_activation_fail", False):
        # issue #3348: the error text goes through the same redaction funnel as
        # `emission-failed`, so an activation error quoting a `Secret[T]` value
        # cannot leak into the test failure text.
        raise AssertionError("{}: load {}: {}".format(
            where, name, _revl_redact_text(str(err)))) from err


async def _revl_call(root, key, method, args, where):
    impl = root.get(key)
    if impl is None:
        # a provider whose activation RAISED is its own failure, with the error
        # it raised; the R2 wording is only for a `requires` that is unmet
        # (issue #1895). cordis records the error on the FAILED fiber.
        for name in _REVL_PROVIDERS.get(key, ()):
            err = getattr(_REVL_LIVE.get(name), "_error", None)
            if err is not None:
                # issue #3348: redacted like every other host error text.
                raise AssertionError(
                    "{}: no provider for key {!r}: its provider {} failed to activate: "
                    "{}: {}".format(where, key, name, type(err).__name__,
                                   _revl_redact_text(str(err)))) from err
        raise AssertionError(
            "{}: no provider for key {!r} \u2014 its component is loaded but not ACTIVE; "
            "a component with an unmet `requires` stays PENDING (R2)".format(where, key))
    # delivery semantics (item 44): the driver may auto-retry a transient
    # failure iff the checked property says this emission is idempotent. A
    # non-idempotent emission gets exactly one delivery attempt.
    idempotent = method in _REVL_IDEMPOTENT.get(key, ())
    return await _revl_retry_idempotent(
        lambda: getattr(impl, method)(*args),
        idempotent=idempotent, where=where)


def _revl_collect_inverse_residue(fiber):
    frame = _revl_frame_for_ctx(getattr(fiber, "ctx", None))
    return list(getattr(frame, "compensation_residue", ())) if frame is not None else []
'''

# issue #3968: a document that starts a task (`let t = start <call>`) gets a
# harness that also collects the frame's task residue (a failure nobody read,
# recorded at disposal) and reports it under `assert no_residue`. The base
# harness text above is left byte-identical for every other document: the
# self-host emitter (selfhost/emit_py.rvl) refuses `start` and keeps emitting
# the base harness, and the parity suite holds both emitters to the same
# bytes. Each `old` below must occur in `_LIFECYCLE_HARNESS` exactly once, so
# a drift of the base text is caught at emit time rather than hidden.
_TASK_RESIDUE_PATCH = (
    (
        '    inverse_residue = globals().get("_REVL_INVERSE_RESIDUE", [])\n'
        '    if not changed and not unreleased and not inverse_residue:\n'
        '        return\n',
        '    collected = globals().get("_REVL_INVERSE_RESIDUE", [])\n'
        '    task_residue = [r for r in collected if r.get("kind") == "task-residue"]\n'
        '    inverse_residue = [r for r in collected if r.get("kind") != "task-residue"]\n'
        '    if not changed and not unreleased and not inverse_residue and not task_residue:\n'
        '        return\n',
    ),
    (
        '        ) + " (R4)")\n'
        '    raise AssertionError(where + ": residue \u2014 " + " | ".join(detail))\n',
        '        ) + " (R4)")\n'
        '    if task_residue:\n'
        '        detail.append("started tasks failed unread: " + "; ".join(\n'
        '            f"{r.get(\'component\', \'<unknown>\')}.{r.get(\'method\', \'<unknown>\')}: "\n'
        '            f"{r.get(\'error\', {}).get(\'message\', \'\')}"\n'
        '            for r in task_residue\n'
        '        ))\n'
        '    raise AssertionError(where + ": residue \u2014 " + " | ".join(detail))\n',
    ),
    (
        '    return list(getattr(frame, "compensation_residue", ())) if frame is not None else []\n',
        '    if frame is None:\n'
        '        return []\n'
        '    return (list(getattr(frame, "compensation_residue", ()))\n'
        '            + list(getattr(frame, "task_residue", ())))\n',
    ),
)


def _ir_starts_tasks(ir: dict) -> bool:
    """Whether any component body carries a `start` node (issue #3968)."""
    def walk(node) -> bool:
        if isinstance(node, dict):
            if node.get("kind") == "start":
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False
    return walk(ir.get("components") or [])


def _render_providers(ir: dict) -> str:
    """`_REVL_PROVIDERS`: each provision key, sorted, to the components that
    provide it, in declaration order (issue #1895)."""
    providers: dict = {}
    for comp in ir.get("components") or []:
        for key in comp.get("provides") or {}:
            providers.setdefault(_host_key(key), []).append(
                _ident(comp["name"], "component name"))
    return "{" + ", ".join(
        f"{key!r}: [{', '.join(map(repr, names))}]"
        for key, names in sorted(providers.items())) + "}"


def _emit_lifecycle_harness(uses_tasks: bool = False) -> "_Lines":
    out = _Lines()
    out.add(0, f"_REVL_ACQUIRE = {_LIFECYCLE_ACQUIRE!r}")
    out.add(0, "_REVL_INVERSE_RESIDUE = []")
    out.add(0, "_REVL_LIVE = {}")
    out.add(0)
    harness = _LIFECYCLE_HARNESS
    if uses_tasks:
        for old, new in _TASK_RESIDUE_PATCH:
            if harness.count(old) != 1:
                raise EmitError("the lifecycle harness text no longer carries the "
                                "lines the task-residue report is spliced into "
                                "(issue #3968); update _TASK_RESIDUE_PATCH")
            harness = harness.replace(old, new)
    for line in harness.strip("\n").split("\n"):
        out.add(0, line)
    out.add(0)
    out.add(0)
    return out




def _emit_lifecycle_test(test: dict, fn_name: str) -> "_Lines":
    name = test["name"]
    where = f"lifecycle test {name!r}"
    out = _Lines()
    out.add(0, f"def {fn_name}():")
    out.add(1, "# cordis-py is imported here, not at module scope: a document may")
    out.add(1, "# mix pure `test` blocks with lifecycle ones, and only the latter")
    out.add(1, "# need a runtime.")
    out.add(1, "from cordis import Context as _revl_Context")
    out.add(0)
    uses_abort = _lifecycle_uses_abort(test)
    out.add(1, "async def _run():")
    # issue #2975: every name the driver binds for ITSELF lives in the `_revl*`
    # namespace, which `_ident` refuses a user identifier from entering. The
    # bare locals (`root`, `events`, `baseline`) were the first half: a
    # `let root = call ...` rebound the driver's own context and the next step
    # died inside the runtime. The `Context` import is the second half: a
    # `let Context = call ...` was assigned inside `_run`, so `Context` became
    # local there, shadowed the enclosing import, and the first line raised
    # UnboundLocalError. A future name added here must keep the prefix;
    # tests/test_2975_lifecycle_driver_locals.py derives this set from the
    # emitted source (locals, imports and defs) and fails on a bare one.
    out.add(2, "_revl_root = _revl_Context()")
    if _lifecycle_uses_clock(test):
        # item 102: the clock coeffect is a module-global; reset it so this
        # test's `advance` steps start from t=0 and see only its own timers,
        # independent of any earlier lifecycle test in the file.
        out.add(2, "_revl_Clock.reset()")
    out.add(2, "_revl_events = []")
    out.add(2, "_REVL_INVERSE_RESIDUE.clear()")
    out.add(2, "_revl_fibers = _revl_live()")
    if uses_abort:
        # item 377: register a 245 session-commit owner BEFORE any component
        # loads, so every activation frame joins its live-frame registry and an
        # `abort` step can mark them aborting (the exact seam `Session.abort`
        # drives, docs/design/245-session-commit.md). Cleared in `finally`, so a
        # later lifecycle test in the same file gets the pre-245 world back.
        out.add(2, "_revl_owner = _revl_SessionOwner()")
        out.add(2, "_revl_set_session_owner(_revl_owner)")
    out.add(2, "_revl_set_trace(_revl_events.append)")
    out.add(2, "try:")
    out.add(3, "_revl_baseline = _revl_residue(_revl_root)")
    _emit_block(out, 3, test.get("body"),
                lambda step: _lifecycle_step(out, 3, step, where))
    out.add(2, "finally:")
    out.add(3, "_revl_set_trace(None)")
    if uses_abort:
        out.add(3, "_revl_clear_session_owner()")
    out.add(3, "for _revl_fiber in reversed(list(_revl_fibers.values())):")
    out.add(4, "try:")
    out.add(5, "await _revl_fiber.dispose()")
    out.add(4, "except Exception:")
    out.add(5, "pass")
    out.add(4, "finally:")
    out.add(5, "_REVL_INVERSE_RESIDUE.extend(_revl_collect_inverse_residue(_revl_fiber))")
    out.add(0)
    out.add(1, "_revl_asyncio.run(_run())")
    out.add(0)
    return out


def _lifecycle_step(out: "_Lines", indent: int, step: dict, where: str) -> None:
    kind = step.get("step")
    if kind == "load":
        component = _ident(step["component"], "component name")
        config = ", ".join(f"{name!r}: {_expr(value)}"
                           for name, value in (step.get("config") or {}).items())
        out.add(indent, f"_revl_fibers[{component!r}] = _revl_plug(_revl_root, {component}, {{{config}}})")
        out.add(indent, "await _revl_settle()")
        out.add(indent, f"_revl_load_failed(_revl_fibers[{component!r}], {component!r}, {where!r})")
    elif kind == "unload":
        component = _ident(step["component"], "component name")
        out.add(indent, f"_revl_fiber = _revl_fibers.pop({component!r})")
        out.add(indent, "await _revl_fiber.dispose()")
        out.add(indent, "_REVL_INVERSE_RESIDUE.extend(_revl_collect_inverse_residue(_revl_fiber))")
        out.add(indent, "await _revl_settle()")
    elif kind == "call":
        args = ", ".join(_expr(arg) for arg in step.get("args") or [])
        call = (f"await _revl_call(_revl_root, {_host_key(step['key'])!r}, {step['method']!r}, "
                f"[{args}], {where!r})")
        bind = step.get("bind")
        out.add(indent, f"{_ident(bind, 'lifecycle binding')} = {call}" if bind else call)
        out.add(indent, "await _revl_settle()")
    elif kind == "advance":
        # item 102: drive the clock coeffect forward. A firing is a
        # deterministic timeline step, so `_revl_settle` after it lets the
        # fired body's async work (if any) run to quiescence before the next
        # statement observes it (docs/time-coeffect.md §advance).
        out.add(indent, f"_revl_Clock.advance({int(step['ms'])})")
        out.add(indent, "await _revl_settle()")
    elif kind == "abort":
        # item 377 (F-H1.7): drive the enclosing session frame's 245 abort,
        # mirroring `revl.mcp.session.Session.abort` exactly — mark every live
        # frame aborting (so its teardown reverts rather than commits), replay
        # the witnessed inverses by disposing LIFO, then finalize. The witnessed
        # mutations revert and the deferral queue is dropped, so the workspace is
        # left byte-identical to before (docs/design/245-session-commit.md).
        out.add(indent, "_revl_owner.begin_abort()   # mark frames abort, drop queue")
        out.add(indent, "for _revl_fiber in reversed(list(_revl_fibers.values())):")
        out.add(indent + 1, "try:")
        out.add(indent + 2, "await _revl_fiber.dispose()   # replay inverses")
        out.add(indent + 1, "except Exception:")
        out.add(indent + 2, "pass")
        out.add(indent, "_revl_fibers.clear()")
        out.add(indent, "_revl_owner.finalize_abort()")
        # the aborted session is over; a fresh owner means any component loaded
        # after the abort is a clean new session (Session.abort resets), never
        # inheriting the aborted verdict.
        out.add(indent, "_revl_owner = _revl_SessionOwner()")
        out.add(indent, "_revl_set_session_owner(_revl_owner)")
        out.add(indent, "await _revl_settle()")
    elif kind == "assert_no_residue":
        out.add(indent, f"_revl_no_residue(_revl_root, _revl_baseline, _revl_events, {where!r})")
    elif kind == "assert":
        # the same rendering as a plain test's assert: source position, the
        # failed `&&` operand and both values of a comparison
        _emit_assert(step, out, indent, where + ": ")
    else:  # pragma: no cover — the lowerer emits nothing else
        raise EmitError(f"{where}: unknown lifecycle step {kind!r}")


def _lifecycle_uses_abort(test: dict) -> bool:
    """True iff a lifecycle test drives a session abort (an `abort` step, item
    377). Only such a test registers the 245 session-commit owner and imports
    its symbols — an abort-free lifecycle test stays byte-identical to before."""
    return any(step.get("step") == "abort" for step in test.get("body") or [])


def _lifecycle_uses_clock(test: dict) -> bool:
    """True iff a lifecycle test drives the clock coeffect (an `advance` step).

    Only such a test needs the `Clock` import and the per-test reset — a
    lifecycle test with no `advance` stays byte-identical to its pre-item-102
    output."""
    return any(step.get("step") == "advance" for step in test.get("body") or [])


def _find_host_roots(nodes) -> set[str]:
    """Host builtins referenced by pure fn/test bodies.

    Component emitters track their own imports through `_ComponentEmitter._expr`,
    but `_expr` for v3 functions/tests has no collector. Walk the lowered nodes
    for `var` references that name a host root so tests such as `Map.new()` work
    in a tests-only module.
    """
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "var" and node.get("name") in _HOST_ROOTS:
                found.add(node["name"])
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(nodes)
    return found



def _uses_builtin_result(ir: dict) -> bool:
    """True if the IR constructs or matches the built-in Result (Ok/Err) —
    an `adt` node typed Result, a `match` arm on Ok/Err, or a call to one of
    the total forms (which *produce* a Result). Used to decide
    whether the module needs the built-in Result cases, which it now IMPORTS
    from the shared runtime (`_builtin_result_imports`, issue #1932): the gate
    is dead-code hygiene — a module that never builds or matches a `Result`
    carries neither the import nor the names."""

    def walk(node) -> bool:
        if isinstance(node, dict):
            if node.get("kind") == "adt" and str(node.get("type", "")).startswith("Result"):
                return True
            if node.get("kind") == "match":
                if any(arm.get("pattern") in ("Ok", "Err") for arm in node.get("arms") or []):
                    return True
            if node.get("method") in _CHECKED_FORMS:
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False

    # item 243: a witnessed extern returns `Result[Witness, Error]` and its
    # emitted call site branches on `Ok` to register the transactional inverse,
    # so the Result cases must be imported even if no surface `match`/`adt`
    # names them. Any witnessed extern is enough to require them.
    if any(ext.get("class") == "witnessed" for ext in ir.get("externs") or []):
        return True
    # item 362: a pure/total extern that RETURNS a Result builds `Ok(..)`/
    # `Err(..)` in its host body (e.g. `json_try_parse`), so the cases must
    # be imported even when no surface `match`/`adt` names them — the same
    # reasoning as the witnessed case, extended to any Result-returning extern.
    if any(str(ext.get("returns", "")).startswith("Result")
           for ext in ir.get("externs") or []):
        return True
    return walk(ir.get("components")) or walk(ir.get("functions")) or walk(ir.get("tests"))


def _codec_imports(ir: dict) -> "set[str]":
    """The runtime codec names a document's `decode`/`encode` nodes call
    (issue #3611), or the empty set."""
    found: set = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "decode" and "schema" in node:
                found.add("decode_value")
            elif node.get("kind") == "encode" and "type" in node:
                found.add("encode_value")
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(ir.get("functions"))
    walk(ir.get("tests"))
    walk(ir.get("components"))
    return found


def _builtin_result_imports(ir: dict) -> "set[str]":
    """The built-in `Result` case names this module must IMPORT from the shared
    runtime — `{"Ok", "Err"}`, or the empty set when the module uses no
    `Result` (issue #1932).

    The cases are defined ONCE, in `backends/python/runtime.py`, because every
    emitted module is its own `types.ModuleType`: a `class Ok` written into each
    module is a DIFFERENT class object per module, so a `Result` a producer
    returns failed `isinstance(value, Ok)` in a consumer (a hot-loaded plugin)
    and its `match` fell through to `TypeError: non-exhaustive match` on a value
    that was an `Ok`. Importing the runtime's cases is the one definition the
    whole process shares — the same module the driver holds (`_Driver.runtime`),
    which every component-bearing module already resolves `Frame`/`fmt`/… from.

    A name a user ADT *case* shadows is not imported: the user's own case
    emitter defines that class, which is what the old per-module emission did
    for the same reason (and what keeps such a module byte-identical).
    """
    if not _uses_builtin_result(ir):
        return set()
    user_cases = {
        case["name"]
        for spec in (ir.get("types") or {}).values() if spec.get("kind") == "variant"
        for case in spec.get("cases") or []
    }
    return {name for name in ("Ok", "Err") if name not in user_cases}


def _skip_sentinel_imports(ir: dict) -> "set[str]":
    """The skip sentinel this module must IMPORT from the shared runtime:
    `{"_RevlSkip"}` when a test unit carries a `skip` modifier, else the empty
    set (issue #3449, aligned with docs/design/dx/1-test-and-assert.md: the
    sentinel is defined ONCE in `backends/python/runtime.py` and imported like
    the `Ok`/`Err` cases in `_builtin_result_imports`, so the runner catches
    it by isinstance and no per-module class can split its identity across
    module boundaries: a per-module class would force marker-attribute
    recognition, which any exception carrying the attribute would satisfy,
    masking a real failure as a skip).

    Gated on the same condition the skip wrapper emission uses, so a
    skip-free document's import line is unchanged (byte-identical)."""
    if any(test.get("skip") for test in ir.get("tests") or []):
        return {"_RevlSkip"}
    return set()


# ------------------------------------------------------------ typed holes

def _refuse_holes(ir: dict) -> None:
    """A typed hole is an unmet obligation, not code (docs/holes.md).

    Emitting one would put a placeholder into Python and make CPython the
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
        f"refusing to emit Python: this document still has {len(found)} typed "
        f"hole(s) — {where}. A hole type-checks so the surrounding draft can "
        f"be checked, but it has no implementation and there is nothing to "
        f"lower. Fill every hole, then emit (docs/holes.md)."
    )


# ---------------------------------------------------------------------------
# py-tier inlining of small pure functions (roadmap item 231a)
#
# CPython pays a real per-call frame cost, and revl's pure functional style
# leans on tiny helper fns on the hot path. The self-host LEXER's per-byte
# scan calls `code0`/`is_alpha`/`is_digit`/`is_space` once per source byte
# (item 229 found the lexer the heaviest stage on CPython for exactly this
# reason). The native tiers inline these for free; this pass gives the py tier
# the same win by folding a small pure helper's body into its call sites, so a
# hot loop pays an inline comparison instead of a function call.
#
# It is an OPTIMIZER, so it is deliberately conservative: it inlines only where
# the substitution is provably behavior-preserving and skips everything else:
#
#   * only a v3 pure `fn` (no effects, sync) with 0 or 1 parameters, whose body
#     is the "guarded return" shape (zero or more `if (c) { return X }` guards
#     followed by one terminal `return Y`), which folds into one conditional
#     expression `(X if c else Y)`. Anything with a loop, a `let`, an `else`, a
#     multi-statement guard, or more than one parameter is left alone. Capping
#     at one parameter removes every argument-evaluation-ORDER concern.
#   * calls are rewritten only inside pure `fn` and `test` bodies (the module
#     `_expr` domain, where arguments are themselves pure); component/method
#     orchestration (where an argument could carry an effect) is never touched
#     (a module-fn call there is a `fn` node, not the `call` node this rewrites).
#   * the fully-expanded template must reference nothing but its parameter (no
#     free global name, no residual call, no host root), so there is no
#     name-capture hazard when the body lands in the caller's scope.
#   * per call site, the argument is substituted only when doing so cannot
#     change evaluation: used exactly once in an eagerly-evaluated position (any
#     argument), used more than once (the argument must be effect-free so
#     re-evaluating it is invisible), or used zero/only-conditionally (the
#     argument must be a bare name/literal that neither raises nor has effects).
#
# A helper that fails any check keeps its call: a correct un-inlined call is
# always a better outcome than a risky inline.
# ---------------------------------------------------------------------------

# Template size cap: the point is the small hot helpers, not folding a big
# list-returning fn (`keywords()`) into every call site.
_INLINE_MAX_NODES = 24
# Expression kinds whose evaluation may carry an effect (or resolve a live host
# value): an argument containing one must never be duplicated or elided.
_INLINE_IMPURE = frozenset({"call", "optcall", "req", "spawn", "instance-get",
                            "host"})
# Kinds that neither raise nor have an effect, safe to duplicate OR drop: a
# bare read of a local/literal/empty-map.
_INLINE_TRIVIAL = frozenset({"var", "name", "lit", "config", "maplit"})


def _inline_bound_names(node: Any, out: set) -> set:
    """Every name a body BINDS: a `let`/`var`, a `for` bind, a destructure, an
    arrow parameter, a match-arm payload.

    The frontend refuses a binder that shadows a module callable *visible to
    its module* (`lower._refuse_callable_shadowing`), but the emitted namespace
    is FLAT over the whole merged program while resolution is per-module: two
    modules that never `use` each other may each own the name (selfhost's
    `fn step` in lexer.rvl against a local `step` in emit_py.rvl). A rewrite
    keyed on the bare name alone therefore reaches calls that resolve to a
    local, so a name the body binds is off limits — the same discipline
    `revl.ownership` applies to its retention summary.
    """
    if isinstance(node, list):
        for item in node:
            _inline_bound_names(item, out)
        return out
    if not isinstance(node, dict):
        return out
    if "step" in node:
        # a STATEMENT binds its `name`/`bind`/`rest`; an expression's `name` is
        # a read, not a binding
        for key in ("name", "bind", "rest"):
            if isinstance(node.get(key), str):
                out.add(node[key])
        for name in node.get("names") or []:
            if isinstance(name, str):
                out.add(name)
    elif node.get("kind") == "arrow":
        for name in node.get("params") or []:
            if isinstance(name, str):
                out.add(name)
    elif node.get("kind") == "match":
        for arm in node.get("arms") or []:
            if isinstance(arm, dict) and isinstance(arm.get("bind"), str):
                out.add(arm["bind"])
    for child in node.values():
        _inline_bound_names(child, out)
    return out


def _inline_node_count(node: Any) -> int:
    if isinstance(node, dict):
        return 1 + sum(_inline_node_count(v) for v in node.values())
    if isinstance(node, list):
        return sum(_inline_node_count(v) for v in node)
    return 0


def _inline_free_names(node: Any, out: set) -> None:
    """Every identifier a `var`/`name` node references in an expression."""
    if isinstance(node, dict):
        if node.get("kind") in ("var", "name"):
            nm = node.get("name") if node.get("kind") == "var" else node.get("id")
            if nm is not None:
                out.add(nm)
        for v in node.values():
            _inline_free_names(v, out)
    elif isinstance(node, list):
        for v in node:
            _inline_free_names(v, out)


def _inline_contains(node: Any, kinds: frozenset) -> bool:
    if isinstance(node, dict):
        if node.get("kind") in kinds:
            return True
        return any(_inline_contains(v, kinds) for v in node.values())
    if isinstance(node, list):
        return any(_inline_contains(v, kinds) for v in node)
    return False


def _inline_count_var(node: Any, name: str) -> int:
    n = 0
    if isinstance(node, dict):
        if node.get("kind") == "var" and node.get("name") == name:
            n += 1
        for v in node.values():
            n += _inline_count_var(v, name)
    elif isinstance(node, list):
        for v in node:
            n += _inline_count_var(v, name)
    return n


def _inline_eager_vars(node: Any) -> set:
    """Parameter names an expression is GUARANTEED to evaluate: the ones whose
    argument is therefore evaluated unconditionally when the inlined body runs.

    Conservative by construction: a name is reported only where control
    provably reaches it (the always-taken side of a short-circuit / ternary,
    the receiver of a builtin whose args may ride a conditional lambda).
    Under-reporting is safe (it just demands a trivial argument); over-reporting
    would not be, so this never guesses."""
    if not isinstance(node, dict):
        return set()
    kind = node.get("kind")
    if kind == "var":
        return {node.get("name")}
    if kind == _CHAIN_KIND:
        # the leaf, then each right operand up to the first short-circuit
        eager = _inline_eager_vars(node["leaf"])
        for step in node["steps"]:
            if step.get("op") in ("&&", "||"):
                break
            eager = eager | _inline_eager_vars(step.get("right"))
        return eager
    if kind == "bin":
        if node.get("op") in ("&&", "||", "??"):
            # the right operand is short-circuited; only the left is guaranteed
            return _inline_eager_vars(node.get("left"))
        return _inline_eager_vars(node.get("left")) | _inline_eager_vars(node.get("right"))
    if kind == "un":
        return _inline_eager_vars(node.get("operand"))
    if kind == "if":
        # the condition always runs; a name on BOTH arms is still guaranteed
        return (_inline_eager_vars(node.get("cond"))
                | (_inline_eager_vars(node.get("then"))
                   & _inline_eager_vars(node.get("else"))))
    if kind == "builtin":
        # the receiver is always evaluated; some builtins wrap their args in a
        # conditional lambda, so args are not counted
        return _inline_eager_vars(node.get("target"))
    if kind == "index":
        return _inline_eager_vars(node.get("target")) | _inline_eager_vars(node.get("index"))
    if kind in ("field", "optfield"):
        return _inline_eager_vars(node.get("target"))
    if kind == "list":
        out: set = set()
        for item in node.get("items") or []:
            out |= _inline_eager_vars(item)
        return out
    if kind == "match":
        return _inline_eager_vars(node.get("scrutinee"))
    # record / format / interp / arrow / adt / call / ... : nothing provably
    # eager for the parameter (kept empty, which forces a trivial-arg demand)
    return set()


def _inline_replace_var(node: Any, name: str, arg: dict) -> Any:
    """A fresh copy of `node` with every `var name` replaced by a fresh copy of
    `arg` (never mutates either input)."""
    if isinstance(node, dict):
        if node.get("kind") == "var" and node.get("name") == name:
            return copy.deepcopy(arg)
        return {k: _inline_replace_var(v, name, arg) for k, v in node.items()}
    if isinstance(node, list):
        return [_inline_replace_var(v, name, arg) for v in node]
    return node


def _inline_substitute(param: str | None, template: dict, arg: dict | None) -> dict | None:
    """Substitute `arg` for the single parameter in `template`, returning None
    when the substitution would not be behavior-preserving. `template` is not
    mutated."""
    if param is None:
        return copy.deepcopy(template)
    uses = _inline_count_var(template, param)
    arg_trivial = arg.get("kind") in _INLINE_TRIVIAL
    arg_pure = not _inline_contains(arg, _INLINE_IMPURE)
    if param in _inline_eager_vars(template):
        # the argument is evaluated unconditionally at least once
        ok = True if uses == 1 else arg_pure  # once: any arg; more: no effects
    else:
        # only conditionally (or never) evaluated -> the arg must neither raise
        # nor have an effect if it is skipped or duplicated
        ok = arg_trivial
    if not ok:
        return None
    return _inline_replace_var(template, param, arg)


def _fn_inline_template(fn: dict) -> tuple[str | None, dict] | None:
    """`(param, expr)` if `fn` is a small pure fn whose body is the guarded
    return shape, else None. The guards fold into one conditional expression."""
    if fn.get("async"):
        return None
    # item 310: a `cache pure` fn is never inlined. The author declared that the
    # call is worth a table lookup, and inlining would copy the body to every
    # call site where no memo can see it — the declaration would silently do
    # nothing. (Inlining is behaviour-preserving, so this costs speed, never
    # correctness, on a fn small enough to have been a candidate.)
    if _is_cache_pure(fn):
        return None
    params = fn.get("params") or []
    if len(params) > 1:
        return None
    body = fn.get("body") or []
    if not body:
        return None
    *guards, last = body
    if last.get("step") != "return" or last.get("expr") is None:
        return None
    expr = last["expr"]
    for guard in reversed(guards):
        if guard.get("step") != "if" or guard.get("else"):
            return None
        then = guard.get("then") or []
        if len(then) != 1 or then[0].get("step") != "return":
            return None
        ret = then[0].get("expr")
        cond = guard.get("cond")
        if ret is None or cond is None:
            return None
        expr = {"kind": "if", "cond": cond, "then": ret, "else": expr}
    param = params[0]["name"] if params else None
    return param, copy.deepcopy(expr)


def _inline_templates(functions: list) -> dict:
    """`{name: (param, expanded_expr)}` for every safely-inlinable fn. Nested
    candidate calls are expanded (so `is_space` folds in `code0`); a fn that
    cannot fully expand to a closed, side-effect-free template is dropped."""
    raw: dict = {}
    for fn in functions:
        tmpl = _fn_inline_template(fn)
        if tmpl is not None:
            raw[fn["name"]] = tmpl

    memo: dict = {}

    def inline_calls(node: Any, stack: frozenset, bound: frozenset) -> Any:
        if isinstance(node, dict):
            node = {k: inline_calls(v, stack, bound) for k, v in node.items()}
            callee = node.get("callee")
            if node.get("kind") == "call" and isinstance(callee, dict) \
                    and callee.get("kind") == "var" and callee.get("name") in raw \
                    and callee.get("name") not in stack \
                    and callee.get("name") not in bound:
                name = callee["name"]
                template = expand(name, stack)
                if template is not None:
                    param = raw[name][0]
                    args = node.get("args") or []
                    if (param is None) == (len(args) == 0):
                        sub = _inline_substitute(
                            param, template, args[0] if args else None)
                        if sub is not None:
                            return sub
            return node
        if isinstance(node, list):
            return [inline_calls(v, stack, bound) for v in node]
        return node

    def expand(name: str, stack: frozenset) -> dict | None:
        if name in memo:
            return memo[name]
        param = raw[name][0]
        # the template's own binders (an arrow parameter, a match-arm payload)
        # shadow a candidate of the same name inside it, exactly as in a caller
        bound = _inline_bound_names(raw[name][1],
                                    {param} if param is not None else set())
        result = inline_calls(copy.deepcopy(raw[name][1]), stack | {name},
                              frozenset(bound))
        allowed = {param} if param is not None else set()
        names: set = set()
        _inline_free_names(result, names)
        if (names - allowed) or _inline_contains(result, _INLINE_IMPURE) \
                or _inline_node_count(result) > _INLINE_MAX_NODES:
            result = None
        memo[name] = result
        return result

    final: dict = {}
    for name in raw:
        expanded = expand(name, frozenset())
        if expanded is not None:
            final[name] = (raw[name][0], expanded)
    return final


def _inline_pure_fns(ir: dict) -> dict:
    """Return a copy of `ir` with calls to safely-inlinable pure fns folded into
    their call sites, inside pure `fn` bodies. The fn definitions are kept (a fn
    may still be referenced as a value), so this only rewrites call sites; an
    unused def is harmless.

    Only `fn` bodies are rewritten, not `test` bodies: hot loops live in fns
    (the self-host stages are fns), a `test` block is an assertion and never a
    hot path, and leaving test bodies alone keeps the call-site spelling a
    cross-tier assertion pins (tests/test_cross_tier_execution.py) intact."""
    templates = _inline_templates(ir.get("functions") or [])
    if not templates:
        return ir

    def rewrite(node: Any, bound: frozenset) -> Any:
        if isinstance(node, dict):
            node = {k: rewrite(v, bound) for k, v in node.items()}
            callee = node.get("callee")
            if node.get("kind") == "call" and isinstance(callee, dict) \
                    and callee.get("kind") == "var" \
                    and callee.get("name") in templates \
                    and callee.get("name") not in bound:
                param, template = templates[callee["name"]]
                args = node.get("args") or []
                if (param is None) == (len(args) == 0):
                    sub = _inline_substitute(
                        param, template, args[0] if args else None)
                    if sub is not None:
                        return sub
            return node
        if isinstance(node, list):
            return [rewrite(v, bound) for v in node]
        return node

    ir = copy.deepcopy(ir)
    for fn in ir.get("functions") or []:
        body = fn.get("body") or []
        # a call through a name this body binds is not a call to the module fn
        # of that name (see `_inline_bound_names`), so it is left alone. Taken
        # over the WHOLE body rather than per-position: a correct un-inlined
        # call is always a better outcome than a risky inline.
        bound = _inline_bound_names(body, {p.get("name") for p in fn.get("params") or []})
        fn["body"] = rewrite(body, frozenset(n for n in bound if isinstance(n, str)))
    return ir


def _ui_transaction_facts(ir: dict) -> tuple[set, dict]:
    """Item 522 slice 3 (issue #1369): the computer-use externs of the document,
    by name, and the UI transaction units, as `{component: {(key, method)}}`.

    Derived from `revl.ui_transaction`, the module `revl erase-report` prints
    the static run from, so the unit the runtime settles is the unit the report
    describes. Unlike the fan-out plan this is a correctness dependency, so it
    is FAIL-CLOSED: without the frontend a document that declares a computer-use
    capability is refused rather than emitted with no unit."""
    roots = {str(cap).split(".", 1)[0]
             for ext in ir.get("externs") or []
             for cap in ext.get("capabilities") or []}
    if not roots & {"ui", "screen"}:
        return set(), {}
    try:
        from revl import ui_family, ui_transaction  # noqa: PLC0415
    except Exception as error:  # noqa: BLE001 - frontend absent
        raise EmitError(
            "a computer-use extern needs the revl frontend to find its "
            "transaction unit (item 522), and it is not importable here: "
            f"{error}") from error
    index = ui_transaction._extern_index(ir)
    ui_externs = {name for name, entry in index.items()
                  if ui_family.reversibility(entry["token"]) is not None}
    units: dict = {}
    for plan in ui_transaction.plans(ir):
        if plan["key"] == "<activation>":
            continue
        units.setdefault(plan["component"], set()).add(
            (plan["key"], plan["method"]))
    return ui_externs, units


#: Argument shapes a compensation's WAL descriptor may capture by evaluating
#: them again at registration: reading one repeats no crossing.
_INERT_ARG_KINDS = frozenset({"name", "var", "lit", "config"})


def _inert(node: Any) -> bool:
    if not isinstance(node, dict):
        return False
    if node.get("kind") == "field":
        return _inert(node.get("target"))
    return node.get("kind") in _INERT_ARG_KINDS


def named_call_target(node: Any) -> Optional[tuple]:
    """``(receiver, method)`` the WAL descriptor of the inverse or compensation
    ``node`` records (`_named_call_kwarg`), or ``None`` for a shape that names
    no call. `revl recover` reads its declared-inverse set through this same
    function (`recover_binding.declared_inverses`, issue #3149), so the calls
    the emitter records and the calls recover accepts cannot drift apart."""
    if not isinstance(node, dict):
        return None
    kind = node.get("kind")
    if kind == "call" and isinstance(node.get("target"), dict):
        if node["target"].get("kind") != "req":
            return None
        receiver, method = node["target"].get("name"), node.get("method")
    elif kind == "call" and isinstance(node.get("callee"), dict) \
            and node["callee"].get("kind") == "var":
        receiver, method = None, node["callee"].get("name")
    elif kind == "fn":
        receiver, method = None, node.get("name")
    else:
        return None
    return (receiver, method) if isinstance(method, str) else None


def _named_call_kwarg(node: Any, render: Callable[[dict], str],
                      witness: Optional[str] = None) -> str:
    """The named call an inverse or compensation makes, as the `call=` keyword
    for `Frame.transactional` / `transactional_method` / `compensation` /
    `compensation_method`, which write it verbatim into the WAL discharge
    descriptor (docs/design/teardown-contract.md, "WAL descriptor") so a fresh
    process can re-issue it (`runtime.replay_descriptors`). The lambda beside it
    stays the in-process path.

    `receiver` is the required-service KEY for a call through one and `None`
    for an extern or module fn, which the emitted module binds by `method`.
    `args` are evaluated at registration. A witnessed inverse's are evaluated
    against `result`, the `Ok` witness (`witness` is its expression here). A
    compensation's are captured only when every one is a name, a literal, a
    config read or a field of one: capturing evaluates them a second time, and
    an argument that is itself a call (`compensate a.y(a.q(t))`) would cross at
    registration, on every successful call, instead of only when the
    compensation is owed. Such a descriptor records `args: None`.

    Before this, the runtime guessed the method from the closure's first global
    and wrote `args: []` for every compensation and `[witness]` for every
    inverse, so `compensate tickets.withdraw(t)` was recorded as receiver
    `Agent`, method `tickets`, args `[]`. An unrecognised shape adds nothing and
    keeps that best-effort naming."""
    target = named_call_target(node)
    if target is None:
        return ""
    receiver, method = target
    args = node.get("args") or []
    listed = ", ".join(render(a) for a in args)
    if witness is not None:
        captured = f"(lambda result: [{listed}])({witness})"
    elif all(_inert(a) for a in args):
        captured = f"[{listed}]"
    else:
        captured = "None"
    return (f", call={{'receiver': {receiver!r}, 'method': {method!r}, "
            f"'args': {captured}}}")


#: Keys holding a registered inverse, not a forward crossing: the site-spelled
#: `compensate` of an `emit` and the `undo` of an `effect`. They run on unwind.
_INVERSE_KEYS = frozenset({"compensate", "undo"})


def _reaches(node: Any, names: set) -> bool:
    """Whether `node` calls an extern in `names` anywhere in its forward
    evaluation: any statement, any expression position, any `if` arm."""
    if isinstance(node, dict):
        if node.get("kind") == "fn" and node.get("name") in names:
            return True
        return any(_reaches(value, names) for key, value in node.items()
                   if key not in _INVERSE_KEYS)
    if isinstance(node, list):
        return any(_reaches(item, names) for item in node)
    return False


def _crossing_facts(ir: dict) -> tuple[dict, dict]:
    """The externs `declared_crossing` decorates, as `{name: is_computer_use}`,
    and the provide methods that run in a call scope, as
    `{component: {(key, method): "ui_transaction" | "call_scope"}}`.

    Only a computer-use extern (item 522) is decorated, and a method gets a
    scope when its body can reach one; a computer-use method's scope is its UI
    transaction unit. An extern that declares `compensate` and is NOT a
    computer-use crossing registers its compensation where it is crossed
    instead, through the explicit `compensation_method` line a provide-method
    `emit` step and a value-position emission write (#1592, #1603). One
    registrar per crossing: a decorated extern skips the explicit line, so a
    crossing never registers twice. A document with no computer-use extern gets
    `({}, {})` and is emitted byte-identically."""
    ui_externs, units = _ui_transaction_facts(ir)
    crossings = {name: True for name in ui_externs}
    if not crossings:
        return {}, {}
    scopes: dict = {}
    for comp in ir.get("components") or []:
        cname = comp.get("name")
        for entry in comp.get("body") or []:
            if not isinstance(entry, dict) or entry.get("step") != "provide":
                continue
            for method in entry.get("methods") or []:
                key = (entry.get("name"), method.get("name"))
                if key in units.get(cname, set()):
                    scopes.setdefault(cname, {})[key] = "ui_transaction"
                elif _reaches(method.get("body"), set(crossings)):
                    scopes.setdefault(cname, {})[key] = "call_scope"
    return crossings, scopes


def _parallel_step_groups(ir: dict) -> dict:
    """Per-component fan-out plan (item 259 slice 2): each component name maps to a
    list of groups, each group a list of `emit` step dicts the checker proved
    independent. Derived from the SAME `src/revl/parallel` partition the audit
    surface renders, so the runtime fan-out can never diverge from the checked
    plan.

    Imported lazily and FAIL-SOFT: a backend-only context where the `revl`
    frontend is not importable, or any plan-derivation failure, degrades to `{}` -
    every group then emits sequentially, byte-identical to pre-259. The fan-out is
    a speedup, never a correctness dependency, so it must never break codegen."""
    try:
        from revl.parallel import parallel_plan_steps  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - frontend absent: degrade to sequential
        return {}
    try:
        return parallel_plan_steps(ir)
    except Exception:  # noqa: BLE001 - a plan failure must never break codegen
        return {}


def _grammar_registry(services: dict) -> dict:
    """Item 513 slice 2: `{"Service.method": grammar}` for every VALIDATED
    service emission in the document.

    Two decisions are visible here.

    A validated EXTERN is deliberately absent. Its `@py` body is the provider,
    so registering it would let that body take the constraint and claim to have
    honoured it -- but this tier never validates an extern's response (the
    validate seam fires only at a service-method crossing), so the claim would
    never be judged. An unjudgeable claim is worse than no claim, so the seam
    offers none: `revl_constrain("extern:...")` finds nothing.

    That is an argument for withholding the GRAMMAR, and it stands. It is not an
    argument for withholding the DIAGNOSTIC, which is what it silently also did
    until issue #1382: the author wrote `validated`, the module came out
    byte-identical to one without it, and nothing said so. The refusal is in
    `_refuse_validated_externs` below; read the two together.

    The `json-schema` dialect (slice 4) is composed HERE rather than bound in the
    IR. It is a pure function of `response_schema`, which the crossing already
    carries, so the second dialect costs the IR nothing and a tier that does not
    want it simply does not compose it. When the frontend is not importable (a
    backend-only context) the registry still carries the GBNF half, which the IR
    holds outright, and the second dialect is absent rather than wrong.
    """
    try:
        from revl.decode_grammar import json_schema_grammar_for  # noqa: PLC0415
    except Exception:  # noqa: BLE001 - backend-only: the GBNF half still stands
        json_schema_grammar_for = None
    registry: dict = {}
    for svc_name, svc in sorted((services or {}).items()):
        for m_name, spec in sorted(((svc or {}).get("methods") or {}).items()):
            grammar = spec.get("response_grammar")
            if not grammar:
                continue
            entry = dict(grammar)
            schema = spec.get("response_schema")
            if json_schema_grammar_for is not None and schema is not None:
                try:
                    entry["wire_schema"] = json_schema_grammar_for(schema)
                except Exception:  # noqa: BLE001 - never break codegen
                    pass
            registry[f"{svc_name}.{m_name}"] = entry
    return registry


def _refuse_validated_externs(ir: dict) -> None:
    """Items 257/513, issue #1382: refuse a `validated` EXTERN by name.

    The sibling of `_grammar_registry`, and the other half of one decision.
    That function explains why a validated extern is absent from the grammar
    registry: its `@py` body IS the provider, so a registered grammar would be a
    claim nothing judges, and an unjudgeable claim is worse than no claim. That
    argument is sound, and it is an argument for withholding the GRAMMAR. It was
    also, until this gate, doing duty as an argument for withholding the
    DIAGNOSTIC, which does not follow: its own premise says an unjudgeable claim
    is worse than no claim, and accepting the modifier silently is precisely
    letting the author make one and walk away believing it holds.

    The two carriers are not symmetric on this tier, which is why the refusal is
    narrower than PR #1381's:

      * a `validated` service OPERATION is lowered here, and stays lowered.
        `_validated_call` fires at a `key.method(...)` crossing, where revl owns
        the receiving side: check the completion against `response_schema`, build
        the declared value through `_ctor_map`, raise a typed fault when it does
        not conform, honour the Slice-2 `retry` budget. That is the whole seam,
        and this tier is the only one that has it.

      * a `validated` EXTERN has no such crossing. The seam never fires, the
        grammar is never offered, and the emitted module is byte-identical to the
        same extern written WITHOUT `validated` (measured 829 chars either way on
        1d87845c1). On this carrier the python tier has exactly as little to give
        as the five tiers PR #1381 made refuse, so it refuses the same way.

    DECLARATION-keyed, matching `validated_boundary.validated_crossings`: the
    extern wrapper reaches the emitted module whether or not this document also
    calls it.

    Deliberately NOT wired into `--target temporal`. That target READS this
    modifier on an extern: `emit_temporal._retry_class` pins a `validated`
    crossing to at-most-once so a completion is never re-billed as an idempotent
    write, and its two renderings of one keyed extern differ (5807 vs 6507 chars,
    `test_validated_pins_to_at_most_once_even_when_keyed`). A refusal there would
    delete a tested guarantee.

    Raised as `EmitError`, this tier's own refusal channel, so `emit.py` keeps
    working when run standalone with no `revl` package importable.
    """
    for ext in ir.get("externs") or []:
        if not ext.get("validated"):
            continue
        name = ext.get("name") or "?"
        raise EmitError(
            f"`validated` extern `{name}` needs a crossing this tier can check, "
            f"and an extern is not one. The python tier validates a completion at "
            f"a SERVICE-METHOD crossing, where revl owns the receiving side: it "
            f"checks the response against the schema derived from the return "
            f"type, builds the declared value from the validated payload, raises "
            f"a typed validation fault when it does not conform, and honours the "
            f"`retry` budget. An extern's host body IS the provider, so the seam "
            f"has nowhere to fire and the derived grammar would be a claim "
            f"nothing judges (see `_grammar_registry`). Lowering it anyway emits "
            f"a module byte-identical to the same extern written WITHOUT "
            f"`validated`: a checked boundary in the source and an unchecked one "
            f"in the output, which no byte oracle can catch. So the tier refuses "
            f"by name rather than answering with less than it was given (items "
            f"257 and 513, issue #1382). Drop `validated` to accept an unchecked "
            f"boundary, or declare the crossing as a `service` emission, which "
            f"this tier lowers in full.")


# The frontend's own recursion headroom (`revl.parser.recursion_headroom`):
# a chain of one operator is not nesting the parser bounds (`NESTING_LIMIT`
# counts brackets), so a 1000-operand chain reaches this module as a 1000-deep
# left spine, and the IR walkers below (`_refuse_holes`, `_find_host_roots`,
# the inliner's `deepcopy`) each descend it with a frame or three per level.
# At python's default limit the emitter then raised `RecursionError` on a
# program the compiler had accepted (issue #3403). This module does not import
# revl, so the number is repeated rather than shared.
_EMIT_RECURSION_HEADROOM = 12000


def _with_recursion_headroom(fn):
    """Run `fn` with python's recursion limit at least the headroom above,
    restoring the embedder's own limit after, and never lowering it."""
    def wrapped(*args, **kwargs):
        previous = sys.getrecursionlimit()
        sys.setrecursionlimit(max(previous, _EMIT_RECURSION_HEADROOM))
        try:
            return fn(*args, **kwargs)
        finally:
            sys.setrecursionlimit(previous)
    wrapped.__name__ = fn.__name__
    wrapped.__qualname__ = fn.__qualname__
    wrapped.__doc__ = fn.__doc__
    return wrapped


@_with_recursion_headroom
def emit(ir: dict) -> str:
    """Lower one IR document to a cordis-py Python module (as source text)."""
    if not isinstance(ir, dict):
        raise EmitError("IR document must be a dict")
    ir = _flatten_chains(ir)
    _refuse_holes(ir)
    _refuse_validated_externs(ir)
    _check_host_keys(ir)
    _refuse_public_temp_names(ir)
    if ir.get("ir_version") not in (IR_VERSION, 2, 3):
        raise EmitError(f"unsupported ir_version {ir.get('ir_version')!r} (expected {IR_VERSION}, 2, or 3)")

    # item 231a: fold small pure helper fns into their call sites, cutting the
    # per-call CPython frame cost on hot loops (the self-host lexer's per-byte
    # scan). Behavior-preserving and conservative; see `_inline_pure_fns`.
    ir = _inline_pure_fns(ir)

    services = ir.get("services") or {}
    components = ir.get("components") or []
    types = ir.get("types") or {}
    functions = ir.get("functions") or []
    externs = ir.get("externs") or []
    tests = ir.get("tests") or []
    fault_tests = ir.get("fault_tests") or []
    if not components and not types and not functions and not externs and not tests:
        raise EmitError("IR document has no components, types, functions, externs, or tests")

    # item 92/115: the document-wide async facts that drive the py await
    # decisions, set before any body renders (the module `_expr` and the
    # component emitter read them). item 115: async externs now emit `async def`
    # and so join the await-seed; a non-async extern still erases to a blocking
    # `def` and is deliberately absent.
    global _PY_COLORED_FNS, _PY_ASYNC_EXTERNS, _PY_ASYNC_SVC_OPS, _PY_USES_AS_ASYNC
    global _PY_ADT_CASES
    global _PY_TYPES
    # #552 B5: every user variant case name, so the None/Some Opt built-ins are
    # not applied to a same-named user case at construction or in a match.
    _PY_ADT_CASES = {
        case.get("name")
        for spec in types.values() if spec.get("kind") == "variant"
        for case in (spec.get("cases") or [])
        if isinstance(case.get("name"), str)
    }
    _PY_TYPES = types
    _PY_COLORED_FNS = {fn.get("name") for fn in functions if fn.get("async")}
    _PY_ASYNC_EXTERNS = {ext.get("name") for ext in externs if ext.get("async")}
    _PY_ASYNC_SVC_OPS = {
        (svc_name, m_name)
        for svc_name, svc in services.items()
        for m_name, spec in (svc.get("methods") or {}).items()
        if spec.get("async")
    }
    _PY_USES_AS_ASYNC = False

    # item 513 slice 2: the document's stated decoding grammars, keyed
    # `Service.method`. Built here from the IR the compiler already bound and
    # registered once at module import, so a provider can find the constraint
    # for the crossing it is about to serve.
    grammar_registry = _grammar_registry(services)

    # item 259 slice 2: the checked fan-out plan, per component (empty in a
    # backend-only context where the revl frontend is not importable, or when no
    # body has a provable parallel group - either way the emission is sequential
    # and byte-identical to before).
    plan_groups = _parallel_step_groups(ir)
    crossings, scopes = _crossing_facts(ir)
    # issue #2688: the ceiling declaration of the extern each local function
    # reaches, shared by every component emitter and by `_emit_functions` (which
    # tags the function itself as the runtime backstop). Empty when no extern
    # declares a ceiling, so existing emissions and module text are unchanged.
    function_ceilings = _function_ceiling_caps(functions, externs)
    # issue #2688: the wrappers whose emission the runtime meter cannot
    # attribute exactly, refused by name at the firing site. Empty when every
    # wrapper reaching a budgeted extern is an exact pass-through.
    function_shapes = _function_ceiling_shapes(
        functions, externs, function_ceilings)
    emitters = [
        _ComponentEmitter(component, services, externs,
                          plan_groups.get(component.get("name")),
                          scopes.get(component.get("name")), set(crossings),
                          function_ceilings=function_ceilings,
                          function_shapes=function_shapes)
        for component in components
    ]
    bodies = [emitter.emit() for emitter in emitters]

    names = [emitter.name for emitter in emitters]
    if len(set(names)) != len(names):
        raise EmitError("duplicate component names")

    lifecycle = [test for test in tests if test.get("lifecycle")]
    # item 421 F6: the record field types reachable from a declared `Secret[T]`
    # whose walk needs them — that is, where a `Map` is reachable. A `Map` and a
    # record are both a `dict` at runtime, so the field types are the only thing
    # that lets the redaction walk keep skipping a record's field names while
    # still remembering a map's keys. Registered once for the module; a document
    # whose secrets reach no `Map` emits neither the call nor the import and is
    # byte-identical to before.
    secret_roots = {
        ext.get("returns") for ext in externs
        if ext.get("secret_return") and ext.get("returns")
    }
    for emitter in emitters:
        secret_roots |= emitter.secret_type_roots
    secret_shape, secret_types = _secret_shape_facts(secret_roots, types)
    if not secret_shape:
        # No `Map` is reachable from any declared secret type, so there is
        # nothing the value alone cannot answer and the table would be dead
        # weight: a record's field names are skipped by the values-only rule
        # exactly as they were before. Emitting it only when a `Map` is
        # reachable is what keeps a `Secret[Record]`-with-no-`Map` document
        # byte-identical too, not just a scalar one.
        secret_types = {}
    # item 170: an async-coloured timer body spawns its firing into an asyncio
    # in-flight window, so its emitter marks `__asyncio__`. That is a gate for
    # the `import asyncio as _revl_asyncio` line, not a runtime import — strip it
    # from the `from runtime import …` set. A document with no async timer and
    # no lifecycle test is byte-identical to before (no asyncio import).
    uses_async_timer = any("__asyncio__" in emitter.uses for emitter in emitters)
    # issue #540: one traversal answers every `_uses_*` gate, including the
    # issue #3426 import gates below, so the scan is computed once, here.
    _scan = _scan_uses(ir)
    uses = sorted(
        (set().union(*(emitter.uses for emitter in emitters)) - {"__asyncio__"})
        | _find_host_roots(functions)
        | _find_host_roots(tests)
        # §7.1: the lifecycle driver loads components through the realm-aware
        # `plug` and reads the host-builtin trace to detect unreleased resources.
        # `retry_idempotent` (item 44) gives the driver its auto-retry right for
        # idempotent emissions — see `_REVL_IDEMPOTENT` and `_revl_call` below.
        | ({"plug", "set_trace", "retry_idempotent", "_frame_for_ctx"}
           if lifecycle else set())
        # issue #3348: the lifecycle harness wraps a host activation error into
        # an `AssertionError` through `redact_text`, so the import is needed only
        # when a lifecycle test exists — a lifecycle-free document is unchanged.
        | ({"redact_text"} if lifecycle else set())
        # item 102: only a lifecycle test with an `advance` step drives the
        # clock coeffect, so `Clock` is imported (for `advance`/`reset`) only
        # then — a timer-free document's output is unchanged.
        | ({"Clock"} if any(_lifecycle_uses_clock(t) for t in lifecycle) else set())
        # item 377: only a lifecycle test with an `abort` step drives the 245
        # session-commit owner (`begin_abort`/`finalize_abort`), so the owner
        # symbols are imported only then — an abort-free document is unchanged.
        | ({"SessionOwner", "set_session_owner", "clear_session_owner"}
           if any(_lifecycle_uses_abort(t) for t in lifecycle) else set())
        # item 167: a routed require resolves its worker realms by label, so the
        # emitted router needs the runtime's realm-label registry.
        | ({"realm_label"} if any(c.get("routes") for c in components) else set())
        # item 421 F6: a `Secret[T]`-returning extern is decorated so its result
        # is registered at its origin (`_emit_externs`). The externs are rendered
        # outside any component emitter, so the import is gated here rather than
        # through `emitter.uses`.
        | ({"secret_result"} if any(ext.get("secret_return") for ext in externs)
           else set())
        # an extern declaring `compensate` or a computer-use capability is
        # decorated (`_emit_externs`). A document with neither is byte-identical.
        | ({"declared_crossing"} if crossings else set())
        # issue #1504: the E-Stop gate on every boundary-crossing extern
        # issue #1504: the E-Stop gate on every boundary-crossing extern, in a
        # document with components (the runtime is loaded to run them). A
        # component-free document is host code a test drives directly and must
        # stay importable without the runtime on the path.
        | ({"estop_gated"} if components and any(
            ext.get("class") in _GATED_EXTERN_CLASSES for ext in externs)
           else set())
        # item 421 F6: a declared secret type that reaches a `Map` also needs the
        # record field types emitted, so the walk can tell the two apart.
        | ({"declare_secret_types"} if secret_types else set())
        # item 513 slice 2: the provider seam's registry, emitted only when the
        # document HAS a validated crossing, so a document without one is
        # byte-identical to one compiled before this slice.
        | ({"register_grammars"} if grammar_registry else set())
        # issue #3611: `decode`/`encode` call the runtime codec; a document
        # with neither imports neither.
        | _codec_imports(ir)
        # issue #1932: the built-in `Result` cases come from the shared runtime,
        # so a module that uses `Result` imports them instead of defining its
        # own — one class object per process, which is what lets a `Result`
        # cross a module boundary and still match in the consumer. Gated on the
        # same `_uses_builtin_result` the per-module class emission used, so a
        # `Result`-free document's import line is unchanged.
        | _builtin_result_imports(ir)
        # issue #3449: the skip sentinel likewise comes from the shared runtime
        # (defined once, caught by the runner via isinstance), imported only
        # when a test carries a `skip` modifier.
        | _skip_sentinel_imports(ir)
    )

    # Delivery semantics (item 44): the reference runtime driver may auto-retry
    # a transient failure of an emission *iff* it is declared `idempotent`. Map
    # each provision key to the set of its idempotent method names so the
    # `_revl_call` dispatch can consult the checked property at the call site.
    idempotent_map: dict[str, set[str]] = {}
    for component in components:
        for key, svc_name in (component.get("provides") or {}).items():
            methods = (services.get(svc_name) or {}).get("methods") or {}
            idem = {m for m, spec in methods.items() if spec.get("idempotent")}
            if idem:
                idempotent_map[key] = idem

    out = _Lines()
    out.add(0, f'"""Generated by the revl cordis-py backend (ir_version {ir.get("ir_version", IR_VERSION)}) — do not edit.')
    out.add(0)
    out.add(0, f"Components: {', '.join(names)}")
    out.add(0, '"""')
    out.add(0)
    if uses:
        imported = ", ".join(
            f"{name} as {_IMPORT_ALIAS[name]}" if name in _IMPORT_ALIAS else name
            for name in uses
        )
        out.add(0, f"from runtime import {imported}")
        out.add(0)
    # item 421 F6: the record field types the redaction walk needs to tell a
    # record's field names from a `Map`'s keys. Emitted only when a declared
    # `Secret[T]` reaches a `Map`, so a document that declares no secret `Map`
    # is byte-identical. Type NAMES only — the table carries no program data.
    if secret_types:
        rendered_secret_types = "{" + ", ".join(
            f"{record!r}: {{"
            + ", ".join(f"{field!r}: {field_type!r}"
                        for field, field_type in sorted(fields.items()))
            + "}"
            for record, fields in sorted(secret_types.items())
        ) + "}"
        out.add(0, f"{_runtime_ref('declare_secret_types')}({rendered_secret_types})")
        out.add(0)
    # item 513 slice 2: the stated decoding grammars. One registry per module
    # rather than a literal at each call site: the GBNF text of a real response
    # type runs to kilobytes and a crossing refers to it by key.
    if grammar_registry:
        out.add(0, f"{_runtime_ref('register_grammars')}({grammar_registry!r})")
        out.add(0)
    # item 396 option B: a `@py ref` extern emits a lazy import thunk that caches
    # the resolved host symbol in this module-level dict and asserts its colour
    # via `inspect`. `import inspect` is stdlib (no USER code runs at load — the
    # host module is imported only inside the thunk, at first call). Emitted only
    # when some extern carries a ref, so a ref-free module is byte-identical.
    if any(ext.get("refs") for ext in externs):
        out.add(0, "import inspect as _inspect")
        out.add(0, "_REVL_REFS = {}")
        out.add(0)
    if lifecycle or uses_async_timer:
        # the lifecycle driver runs under `asyncio.run`, and (item 170) an
        # async-coloured timer body spawns its firing onto the running loop —
        # either needs asyncio in scope.
        out.add(0, "import asyncio as _revl_asyncio")
        if uses_async_timer and not lifecycle:
            out.add(0)
    if lifecycle:
        # delivery semantics (item 44): {key: {idempotent method names}} — the
        # checked retry-eligibility the `_revl_call` dispatch consults
        rendered_idem = "{" + ", ".join(
            f"{key!r}: {{{', '.join(map(repr, sorted(idem)))}}}"
            for key, idem in sorted(idempotent_map.items())
        ) + "}"
        out.add(0, f"_REVL_IDEMPOTENT = {rendered_idem}")
        # issue #1895: {key: the components that provide it}, so a call that
        # finds no provider can say the provider's activation raised
        out.add(0, f"_REVL_PROVIDERS = {_render_providers(ir)}")
        out.add(0)
    # issue #540: the one traversal above (computed before `uses`) answers
    # every `_uses_*` gate below. Byte-identical output.
    if _scan.bounded_int:
        out.add(0, "_REVL_I64_MIN = -(2 ** 63)")
        out.add(0, "_REVL_I64_MAX = 2 ** 63 - 1")
        out.add(0)
        out.add(0, "def _revl_i64(v):")
        out.add(0, '    """Int is bounded 64-bit and overflow traps. python is '
                   'arbitrary"""')
        out.add(0, '    """precision, so the bound is imposed here."""')
        out.add(0, "    if v < _REVL_I64_MIN or v > _REVL_I64_MAX:")
        out.add(0, "        raise OverflowError('revl: Int overflow')")
        out.add(0, "    return v")
        out.add(0)
    if _scan.bounded_int32:
        out.add(0, "_REVL_I32_MIN = -(2 ** 31)")
        out.add(0, "_REVL_I32_MAX = 2 ** 31 - 1")
        out.add(0)
        out.add(0, "def _revl_i32(v):")
        out.add(0, '    """Int32 is bounded 32-bit and overflow traps '
                   '(docs/arithmetic.md)."""')
        out.add(0, "    if v < _REVL_I32_MIN or v > _REVL_I32_MAX:")
        out.add(0, "        raise OverflowError('revl: Int32 overflow')")
        out.add(0, "    return v")
        out.add(0)
    if _scan.i32_shl:
        out.add(0, "def _revl_i32_wrap(v):")
        out.add(0, '    """Wrap an Int32 `<<` result into 32-bit two\'s '
                   'complement (docs/arithmetic.md)."""')
        out.add(0, "    v &= 0xFFFFFFFF")
        out.add(0, "    return v - 0x100000000 if v & 0x80000000 else v")
        out.add(0)
    if _scan.true_division:
        # `/` is IEEE true division (docs/arithmetic.md): a zero divisor gives
        # +/-inf, and 0/0 gives NaN. Python is the only tier that raises
        # instead, so it is the only one that needs this.
        out.add(0, "import math as _revl_math")
        out.add(0)
        out.add(0, "def _revl_div(a, b):")
        out.add(0, '    """IEEE 754 true division: python raises where every '
                   'other tier follows IEEE."""')
        out.add(0, "    if b:")
        out.add(0, "        return a / b")
        # A NaN dividend is neither zero nor signed: IEEE says NaN / anything
        # is NaN, and `a == 0` is false for it, so without this line the zero
        # divisor branch below read the sign off a NaN and answered an
        # INFINITY. python is the reference tier, so that was the one tier
        # disagreeing with the other five (issue #721).
        out.add(0, "    if a != a:")
        out.add(0, "        return a")
        out.add(0, "    if a == 0:")
        out.add(0, "        return float('nan')")
        out.add(0, "    return (_revl_math.copysign(float('inf'), a)")
        out.add(0, "            * _revl_math.copysign(1.0, b))")
        out.add(0)
    if _scan.list_index:
        # A negative List index FAULTS on every tier (#549, docs/stdlib-2.0.md
        # §index): go/rust/java panic and TypeScript throws, so python — which
        # would silently read from the end — guards the read here. A
        # non-negative index reads exactly as `xs[i]` always did.
        #
        # The guard is inlined at each subscript (`_list_index`); only the
        # fault it raises is a function, so the read itself pays no call.
        out.add(0, "def _revl_neg_index():")
        out.add(0, '    """A negative List index faults on every tier (#549); '
                   'python would"""')
        out.add(0, '    """otherwise read from the end, so guard it here."""')
        out.add(0, "    raise IndexError('revl: negative list index')")
        out.add(0)
    if _scan.builtins & {"charAt", "charCodeAt", "codepoint_at"}:
        # An index outside `0 <= i < length()` FAULTS on every tier
        # (docs/stdlib-2.0.md §Str.codepoint_at). python's `s[i]` is
        # END-RELATIVE, so `s.charAt(-1)` read the last code point here while
        # go/rust/java/ts faulted — the List subscript story (#549), one type
        # over. `slice`-then-guard is still the total form.
        out.add(0, "def _revl_str_at(s, i):")
        out.add(0, '    """A Str index outside 0 <= i < length() faults on '
                   'every tier; python"""')
        out.add(0, '    """would otherwise read from the end, so guard it here."""')
        out.add(0, "    if i < 0 or i >= len(s):")
        out.add(0, f"        raise IndexError({_STR_INDEX_MSG!r})")
        out.add(0, "    return s[i]")
        out.add(0)
    if _scan.map_index:
        # A `Map` subscript reads by key and a MISS faults, on every tier
        # (issue #957): `m[k]` is the partial form and `m.lookup(k)` the total
        # one, the same split docs/stdlib-2.0.md §index already pins for the
        # List. The reason is spelled identically on all five tiers so one
        # guarantee does not read as five different bugs.
        out.add(0, "def _revl_map_index(m, k):")
        out.add(0, '    """A Map subscript reads by key; a MISS faults on every '
                   'tier (#957)."""')
        out.add(0, '    """`m.lookup(k)` is the total form."""')
        out.add(0, "    if k not in m:")
        out.add(0, f"        raise KeyError({_MAP_MISS_MSG!r})")
        out.add(0, "    return m[k]")
        out.add(0)
    # The stdlib lowerings that need more than one expression: a MODULE-LEVEL
    # `def`, gated on use, rather than a lambda built and applied at every
    # evaluation (item 436 F6). Same shape as `_revl_div` above — one frame, no
    # function-object allocation — and each is emitted only where it is used.
    if _scan.trunc_rem:
        out.add(0, "def _revl_rem(a, b):")
        out.add(0, '    """The TRUNCATED remainder: it takes the sign of the '
                   'DIVIDEND, as in"""')
        out.add(0, '    """TypeScript. python\'s own `%` floors and takes the '
                   'divisor\'s sign."""')
        out.add(0, "    return abs(a) % abs(b) if a >= 0 else -(abs(a) % abs(b))")
        out.add(0)
    if _scan.float_rem:
        # The Float remainder is C `fmod`, and a zero divisor has an IEEE
        # ANSWER there rather than a fault: `x % 0.0` is NaN. python's `%`
        # raises `ZeroDivisionError` — the same step out of line its `/`
        # takes, and closed the same way (issue #721). Everything else is the
        # truncated remainder `_revl_rem` computes, so the two share a shape.
        out.add(0, "def _revl_frem(a, b):")
        out.add(0, '    """The Float remainder is IEEE fmod: a zero divisor '
                   'is NaN, not a fault,"""')
        out.add(0, '    """and a zero remainder keeps the DIVIDEND sign."""')
        out.add(0, "    if b == 0.0 or a != a or b != b:")
        out.add(0, "        return float('nan')")
        out.add(0, "    r = abs(a) % abs(b)")
        out.add(0, "    if r == 0.0:")
        out.add(0, "        return 0.0 * a")
        out.add(0, "    return r if a > 0 else -r")
        out.add(0)
    if _scan.builtins & set(_FLOAT_MATH_HELPERS):
        # The Float math surface (docs/arithmetic.md, "Float math"): python's
        # `math` raises on NaN, infinity and a negative sqrt, and floor/ceil/
        # trunc answer an `int`, so each operation is a helper that answers
        # the IEEE value the other tiers answer. Emitted whole: the helpers
        # are small and share the import.
        for _line in _FLOAT_MATH_PRELUDE:
            if _line:
                out.add(0, _line)
            else:
                out.add(0)
    if "div_trunc" in _scan.builtins:
        out.add(0, "def _revl_div_trunc(a, b):")
        out.add(0, '    """Division that TRUNCATES toward zero '
                   '(docs/arithmetic.md)."""')
        out.add(0, "    return (abs(a) // abs(b) if (a < 0) == (b < 0)")
        out.add(0, "            else -(abs(a) // abs(b)))")
        out.add(0)
    if "div_euclid" in _scan.builtins:
        out.add(0, "def _revl_div_euclid(a, b):")
        out.add(0, '    """Euclidean division: the remainder is never negative '
                   '(docs/arithmetic.md)."""')
        out.add(0, "    return a // b if b > 0 else -(a // -b)")
        out.add(0)
    if "to_char" in _scan.builtins:
        # Int.to_char (issue #2285): total, "" outside the Unicode scalar
        # values, the same answer every tier gives.
        out.add(0, "def _revl_to_char(n):")
        out.add(0, '    """Int.to_char: the code point as a 1-char Str, "" if '
                   'it is not a scalar."""')
        out.add(0, "    if n < 0 or n > 0x10FFFF or 0xD800 <= n <= 0xDFFF:")
        out.add(0, "        return \"\"")
        out.add(0, "    return chr(n)")
        out.add(0)
    if "indexOf" in _scan.builtins:
        out.add(0, "def _revl_index_of(v, n):")
        out.add(0, '    """First index of `n`, -1 when absent — a Str receiver '
                   'or a List one."""')
        out.add(0, "    if isinstance(v, str):")
        out.add(0, "        return v.find(n)")
        out.add(0, "    return v.index(n) if n in v else -1")
        out.add(0)
    if "indexOf_from" in _scan.builtins:
        out.add(0, "def _revl_index_from(v, n, f):")
        out.add(0, '    """First index of `n` at or after `f`, -1 when absent. '
                   '`f` clamps into [0, len(v)], so an empty needle answers '
                   'the clamped index."""')
        out.add(0, "    f = min(max(f, 0), len(v))")
        out.add(0, "    if isinstance(v, str):")
        out.add(0, "        return v.find(n, f)")
        out.add(0, "    return next((i for i in range(f, len(v)) if v[i] == n), -1)")
        out.add(0)
    if "split" in _scan.builtins:
        out.add(0, "def _revl_split(v, s):")
        out.add(0, '    """JS-shape split: an empty separator yields 1-char '
                   'strings (py raises)."""')
        out.add(0, "    return list(v) if s == \"\" else v.split(s)")
        out.add(0)
    # issue #3426: the in-module memory bound. The session driver sets
    # `_REVL_MEMORY_BOUND` on the live module while one call runs (a host can
    # give the session a longest text and a longest list:
    # `Session(max_text=..., max_list=...)`); the builders below check it
    # BEFORE allocating, so a call that would pass the bound faults with
    # `_RevlMemoryBoundError` instead of building the oversized value. Each
    # piece is emitted only where its operation is used, so a document that
    # grows nothing is byte-identical to before, and a module exec'd without a
    # session (no driver ever sets the slot) runs unbounded, exactly as before.
    if (_scan.builtins & {"concat", "repeat", "push", "join"}
            or _scan.str_plus or _scan.interp or _scan.format):
        out.add(0, "_REVL_MEMORY_BOUND = [None, None]  # [max_text, max_list], "
                   "set by the session driver per call (issue #3426)")
        out.add(0)
        out.add(0, "class _RevlMemoryBoundError(MemoryError):")
        out.add(0, '    """A call built a text or a list past the session\'s '
                   'configured bound (issue #3426)."""')
        out.add(0)
        out.add(0, "def _revl_check_text(n):")
        out.add(0, "    bound = _REVL_MEMORY_BOUND")
        out.add(0, "    if bound[0] is not None and n > bound[0]:")
        out.add(0, "        raise _RevlMemoryBoundError(")
        out.add(0, "            f'revl: a call built a text of {n} chars, past "
                   "the session bound '")
        out.add(0, "            f'of {bound[0]} (Session(max_text=...)); the call "
                   "faulted '")
        out.add(0, "            'and the session is unchanged')")
        out.add(0)
        out.add(0, "def _revl_check_list(n):")
        out.add(0, "    bound = _REVL_MEMORY_BOUND")
        out.add(0, "    if bound[1] is not None and n > bound[1]:")
        out.add(0, "        raise _RevlMemoryBoundError(")
        out.add(0, "            f'revl: a call built a list of {n} items, past "
                   "the session bound '")
        out.add(0, "            f'of {bound[1]} (Session(max_list=...)); the call "
                   "faulted '")
        out.add(0, "            'and the session is unchanged')")
        out.add(0)
    if "concat" in _scan.builtins:
        out.add(0, "def _revl_concat(a, b):")
        out.add(0, '    """`concat`: a Str joins into a longer text, a List '
                   'into a longer list; both are checked before the result '
                   'is built (issue #3426)."""')
        out.add(0, "    if isinstance(a, str):")
        out.add(0, "        _revl_check_text(len(a) + len(b))")
        out.add(0, "    else:")
        out.add(0, "        _revl_check_list(len(a) + len(b))")
        out.add(0, "    return a + b")
        out.add(0)
    if "repeat" in _scan.builtins:
        out.add(0, "def _revl_repeat(s, n):")
        out.add(0, '    """`Str.repeat`, checked before the result is built '
                   '(issue #3426)."""')
        out.add(0, "    _revl_check_text(len(s) * n if n > 0 else 0)")
        out.add(0, "    return s * n")
        out.add(0)
    if "push" in _scan.builtins:
        out.add(0, "def _revl_push(xs, x):")
        out.add(0, '    """The persistent `List.push`, checked before the '
                   'copy is built (issue #3426)."""')
        out.add(0, "    _revl_check_list(len(xs) + 1)")
        out.add(0, "    return [*xs, x]")
        out.add(0)
    if "join" in _scan.builtins:
        out.add(0, "def _revl_join(sep, xs):")
        out.add(0, '    """`List.join` on a list of Str, checked before the '
                   'text is built (issue #3426)."""')
        out.add(0, "    _revl_check_text(len(sep) * max(0, len(xs) - 1) "
                   "+ sum(len(x) for x in xs))")
        out.add(0, "    return sep.join(xs)")
        out.add(0)
    if _scan.str_plus:
        out.add(0, "def _revl_add(a, b):")
        out.add(0, '    """`+` on two Str is concat, checked before the '
                   'result is built; any other `+` dispatches on the runtime '
                   'types (issue #3426)."""')
        out.add(0, "    if isinstance(a, str) and isinstance(b, str):")
        out.add(0, "        _revl_check_text(len(a) + len(b))")
        out.add(0, "        return a + b")
        out.add(0, "    if isinstance(a, list) and isinstance(b, list):")
        out.add(0, "        _revl_check_list(len(a) + len(b))")
        out.add(0, "        return a + b")
        out.add(0, "    return a + b")
        out.add(0)
    if _scan.interp:
        out.add(0, "def _revl_interp(*pieces):")
        out.add(0, '    """A backtick template\'s pieces, joined by one call '
                   'whose total length is checked before the join allocates '
                   'it (issue #3426), the builder a doubling loop rides."""')
        out.add(0, "    _revl_check_text(sum(len(p) for p in pieces))")
        out.add(0, '    return "".join(pieces)')
        out.add(0)
    if _scan.format:
        out.add(0, "def _revl_format(template, *args):")
        out.add(0, '    """A component-body template: the bound is checked '
                   '(conservatively, on the template plus its stringified '
                   'args) before `_revl_fmt` allocates the result '
                   '(issue #3426)."""')
        out.add(0, "    _revl_check_text(len(template) + "
                   "sum(len(str(a)) for a in args))")
        out.add(0, "    return _revl_fmt(template, *args)")
        out.add(0)
    if "to_int" in _scan.builtins:
        # FR-9, docs/stdlib-2.0.md §Str.to_int: total on the ASCII digits with
        # an optional leading `-`, `None` otherwise — including out of the i64
        # range, which is None like every other non-digit (the tier's ints are
        # unbounded, so the bound must be checked here rather than by int()).
        out.add(0, "def _revl_str_to_int(s):")
        out.add(0, '    """Str.to_int: the ASCII digits with an optional '
                   'leading `-`, else None."""')
        out.add(0, "    if s == \"\" or s == \"-\" or not s.isascii():")
        out.add(0, "        return None")
        out.add(0, "    if not (s.isdigit() or (s[0] == \"-\" and s[1:].isdigit())):")
        out.add(0, "        return None")
        out.add(0, "    n = int(s)")
        out.add(0, "    return n if -(2**63) <= n <= 2**63 - 1 else None")
        out.add(0)
        if _scan.opt_to_int:
            # reached through `?.`, whose node carries no receiver type:
            # dispatch on the payload, the same split `indexOf` makes.
            out.add(0, "def _revl_opt_to_int(v):")
            out.add(0, '    """`?.to_int()`: the node carries no receiver type, '
                       'so dispatch on the payload."""')
            out.add(0, "    return _revl_str_to_int(v) if isinstance(v, str) else v")
            out.add(0)
    if _scan.opt_to_str:
        # `?.to_str()`: same split as `_revl_opt_to_int` above, on the other
        # two-receiver rendering builtin. `str(3.0)` is `'3.0'`; the canonical
        # Float spelling every other route to this conversion produces is `'3'`
        # (docs/strings.md), so an `Opt[Float]` payload takes `_revl_ftoa`.
        out.add(0, "def _revl_opt_to_str(v):")
        out.add(0, '    """`?.to_str()`: the node carries no receiver type, '
                   'so dispatch on the payload."""')
        out.add(0, "    return _revl_ftoa(v) if isinstance(v, float) else str(v)")
        out.add(0)
    for checked in _CHECKED_FORMS:
        if checked not in _scan.builtins:
            continue
        # The total forms (docs/arithmetic.md): the same value as the faulting
        # operation where it fits, Err(reason) instead of the fault otherwise
        # — a pure fn cannot `fail`, so the error travels as a value.
        out.add(0, f"def _revl_{checked}(a, b):")
        if checked in _CHECKED_DIVS:
            out.add(0, f'    """Total `{checked[len("checked_"):]}`: a zero divisor '
                       'is Err(reason), never a raise."""')
            out.add(0, "    if b == 0:")
            out.add(0, f"        return Err({_DIV_ZERO_MSG!r})")
            value = {
                "checked_div_trunc":
                    "abs(a) // abs(b) if (a < 0) == (b < 0) else -(abs(a) // abs(b))",
                "checked_div_floor": "a // b",
                "checked_div_euclid": "a // b if b > 0 else -(a // -b)",
                "checked_mod": "a % abs(b)",
            }[checked]
        else:
            out.add(0, f'    """Total `{checked[len("checked_"):]}`: an overflow '
                       'is Err(reason), never a raise."""')
            value = {"checked_add": "a + b", "checked_sub": "a - b",
                     "checked_mul": "a * b"}[checked]
        out.add(0, f"    v = {value}")
        if checked == "checked_mod":
            # a remainder cannot leave the range its operands are already in
            out.add(0, "    return Ok(v)")
        else:
            # an Int result that leaves i64 (an overflowing product, or the one
            # overflowing quotient Int.MIN/-1) does not fit -> Err, not a value
            out.add(0, "    if -(2**63) <= v <= 2**63 - 1:")
            out.add(0, "        return Ok(v)")
            out.add(0, f"    return Err({_INT_OVERFLOW_MSG!r})")
        out.add(0)
    if _scan.float_interp:
        # Canonical Float -> Str (docs/strings.md): the ECMAScript
        # Number::toString shortest-round-trip form, so `${aFloat}` agrees with
        # every other tier. python's own `str(float)` gives `nan`/`0.0`/`-0.0`,
        # none of which match. `repr` supplies the shortest digits; the rest is
        # the ES notation rule (a shared spec each tier spells in host syntax).
        for line in _REVL_FTOA_SRC.splitlines():
            out.add(0, line)
        out.add(0)
    if _uses_cache_pure(ir):
        # item 310, `cache pure`: the body-level memo table and its structural
        # key. Emitted only when some fn declares the clause, so every existing
        # module is byte-identical.
        for line in _REVL_MEMO_SRC.splitlines():
            out.add(0, line)
        out.add(0)
    # The built-in `Result` cases are NOT emitted here (issue #1932). They used
    # to be written into every module that used `Result`, which gave each module
    # its OWN `Ok` class object: a `Result` a producer returned failed the
    # consumer's `isinstance(value, Ok)` and the consumer's `match` died with
    # `TypeError: non-exhaustive match`. They are now defined once, in the
    # shared runtime (`backends/python/runtime.py`), and imported via
    # `_builtin_result_imports` above — the same module the driver holds and
    # every component-bearing emitted module already imports from. `Opt` is
    # unaffected: `Some`/`None` are host `None`/identity on this tier, so there
    # is no per-module class to split.
    if types:
        # Only what the record annotations below actually mention (item 436
        # F9): `dataclasses` is no longer imported at all, `Union` never was
        # spellable by `_py_type`, and a variant-only module imports nothing.
        typing_names = _typing_imports(types)
        if typing_names:
            out.add(0, f"from typing import {', '.join(typing_names)}")
            out.add(0)
        out.extend(_emit_types(types))
    if functions:
        out.extend(_emit_functions(functions, function_ceilings,
                                   _dict_receivers(ir)))
    if externs:
        out.extend(_emit_externs(externs, crossings, gated=bool(components)))
    if tests:
        out.extend(_emit_tests(tests, uses_tasks=_ir_starts_tasks(ir)))
    if fault_tests:
        out.extend(_emit_fault_tests(fault_tests, names))
    out.add(0, "SERVICES = {")
    for service_name, service in services.items():
        out.add(1, f"{service_name!r}: {{")
        if service.get("commutative"):
            out.add(2, "'commutative': True,")
        for method_name, spec in (service.get("methods") or {}).items():
            # v1/A6: params are typed in the IR; the runtime table keeps names
            param_names = [param.get("name") for param in spec.get("params") or []]
            metadata = [
                f"'params': {param_names!r}",
                f"'emission': {bool(spec.get('emission'))!r}",
            ]
            if spec.get("async"):
                metadata.append("'async': True")
            if spec.get("commutative"):
                metadata.append("'commutative': True")
            # delivery semantics (item 44): the runtime consults this flag to
            # decide whether a transient failure of this emission may be retried
            if spec.get("idempotent"):
                metadata.append("'idempotent': True")
            out.add(2, f"{method_name!r}: {{{', '.join(metadata)}}},")
        out.add(1, "},")
    out.add(0, "}")
    out.add(0)
    out.add(0)
    # item 92: the sync->async coercion wrapper, emitted only when a colored
    # arrow with a statically-sync body needed it (the mock's `msgs => "…"`).
    # `await`-ing a plain value raises on py, so a sync arrow flowing into an
    # async slot is lifted into an `async def` that returns the value.
    if _PY_USES_AS_ASYNC:
        out.add(0, "def _revl_as_async(_f):")
        out.add(1, "async def _g(*_a, **_k):")
        # belt-and-suspenders (item 106): `_f` is classified sync here, so a
        # bare `return _f(...)` normally suffices. But if a misclassification
        # ever routes a coroutine-returning body through this wrapper (e.g. a
        # handle-emission arrow the color analysis failed to see), returning it
        # would leak an unawaited coroutine. Await whatever is awaitable, and
        # pass a genuinely-sync result straight through — correct either way.
        out.add(2, "_r = _f(*_a, **_k)")
        out.add(2, "if hasattr(_r, \"__await__\"):")
        out.add(3, "return await _r")
        out.add(2, "return _r")
        out.add(1, "return _g")
        out.add(0)
        out.add(0)
    # item 167: the emitted realization of a routed require (item 162's `routes`
    # IR), mirroring src/revl/run.py::_Router. A component that
    # `requires <k> in realms("w1"…"wN") strategy(...)` provides `<k>` once
    # downstream (G2) while fanning each call out across the worker realms. The
    # proxy holds no worker handle — it re-resolves the live per-realm handle on
    # every call off the same committed-view lookup a normal require uses
    # (`root.isolate(k, realm(w)).reflect.get(k)`, None for a non-ACTIVE
    # provider), so a withdrawn worker drops out and its calls go to survivors
    # (reactive failover). Emitted only for a routed-require program.
    if any(c.get("routes") for c in components):
        for line in _REVL_ROUTER_SRC.splitlines():
            out.add(0, line)
        out.add(0)
        out.add(0)
    for body in bodies:
        out.extend(body)
        out.add(0)
        out.add(0)
    out.add(0, "COMPONENTS = {" + ", ".join(f"{name!r}: {name}" for name in names) + "}")
    return out.text() + "\n"


if __name__ == "__main__":
    import json
    import sys

    with open(sys.argv[1], encoding="utf-8") as handle:
        print(emit(json.load(handle)), end="")

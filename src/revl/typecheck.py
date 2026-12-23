"""Bidirectional type checking for revl 2.0 (sound where declared).

Design (see the "type safety" milestone discussion):

- Every *boundary* already carries declared types (services, fns, externs,
  config, ADTs), so no global inference is needed: expressions are checked
  *against* declarations and inferred locally.
- The checker is **sound where types are known and silent where they are
  not**: a definite mismatch between two known types is an error; positions
  whose types cannot be recovered stay unchecked and are the documented
  gradual frontier. What is still on that frontier:
    * host-valued objects (`Map.new()`, `Pool.open(..)`, `Job.run(..)` and
      every member reached through one) — the call form's *arguments* are
      checked against `_HOST_ARG_SIG`, a constructor form infers its family so
      receiver-form method calls are checked too (`_HOST_FAMILIES`), but every
      *result* is opaque;
    * an arrow with **no expected type and no parameter annotations**
      (`let g = v => v + 1`) — its body is still walked, but the arrow
      itself has no type. An arrow in checking position, or one whose
      parameters are annotated, is typed and checked (see "function types");
    * function *values* inside a component body (stratum 3): `infer_ir`
      names an arrow whose signature the lowering proved complete, but does
      not walk its body and types no call through one, so an arrow that
      reaches a `provide` method body is still unchecked inside. Stratum 1
      (`fn`/`test` bodies) is where function types are checked
      (docs/function-types.md §limits);
    * a `let x: T` annotation in a `provide` method body: the annotation is
      recorded so later reads are typed against it, but the bound value is
      not checked against it (same §limits).
- `Any` and `Value` launder in both directions by design (the gradual
  frontier and the erased dynamic document of stdlib/value.rvl, item 180).
  `Never` does NOT: it is the checker's inferred bottom (`List[Never]` for
  `[]`, `Map[Str, Never]` for `Map.empty()`) and it is uninhabited, so it is
  ONE-WAY. A `Never` flows out into any position, vacuously; nothing flows
  in. The two-way version was an unchecked cast with no cast syntax.
- Function types (docs/function-types.md): `(Int, Str) -> Bool` is a type
  like any other. `parse_type` normalises it to the head `FN_HEAD` with
  `[param..., return]`, so the whole algebra below — unify, substitute,
  compatible, tparam marking — works on it without a special case beyond
  variance.
- `null` has no type: absence is `Opt[T]` (syntax-2.0 §2). The literal is
  rejected in every expression position (config defaults use a separate
  grammar and keep it).
- Opt discipline: `T` is accepted where `Opt[T]` is expected (injection);
  `Opt[T]` where `T` is expected is an error with an unwrap hint.
- Generics: `Never` (empty list) and `Any` are wildcards. A single-uppercase
  name in a `fn` signature that is not a declared type is that fn's implicit
  type parameter; it is marked when the signature table is built, is a wildcard
  only inside that fn's own body, and is unified against the actual arguments
  at every call site. A single-uppercase name that *is* declared (`type S = A |
  B`) is an ordinary nominal type and is checked as one. An explicit `[T]`
  list (roadmap 75(c)) turns the implicit heuristic OFF for that signature:
  only the listed names are type parameters, and a stray one-letter name is an
  ordinary undeclared (opaque nominal) type that errors where it is used.

Two expression dialects are covered:
- `infer_ast`   — parser AST (Expr*) used by pure fn bodies (stratum 1);
  raises on definite operator/branch mismatches when `filename` is given.
- `infer_ir`    — lowered IR nodes used by component bodies (stratum 3).
- `check_ast` / `check_ir` are the CHECK positions of each dialect: an
  expectation pushed inward (a record literal named against a declared
  record's field set, each `if`/`match` arm checked on its own) rather than
  one `compatible` call on a joined inferred type. Both strata have one, and
  they must refuse the same programs (the item 392/404/405 parity contract).
"""

from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import math
import re

from . import model_answer as _model_answer
from ._paths import relpath_or_abs
from .errors import RevlError, foreign_increment_refusal

# reserved keys carried inside the `types` table (type names never start
# with an underscore, so these cannot collide)
FNS_KEY = "__fns__"      # {name: {"params": [type...], "returns": type|None}}
CASES_KEY = "__cases__"  # {case: {"adt": name, "payload": type|None}}
# issue #3611: the record `decode T from v` returns in its `Err` arm, declared
# in stdlib/json.rvl as `{ path: Str, expected: Str, found: Str }`.
DECODE_ERROR_TYPE = "DecodeError"

_NUMERIC = {"Int", "Float", "Int32"}
_SIZED_HEADS = {"Str", "Bytes", "List"}


# ---------------------------------------------------------------- algebra

# The head `parse_type` reports for a function type `(P, ...) -> R`, whose
# args are `[P, ..., R]` — the return type last. It is deliberately spelled
# with characters no identifier may contain, so it can never collide with a
# user type name the way a reserved word like `Fn` would.
FN_HEAD = "->"


def _split_top_level(text: str) -> list[str]:
    """Split on commas outside `[...]`, `(...)` and `{...}`.

    The brace clause keeps a *structural record type* (`{x: Int, y: Int}`,
    item 71) atomic when it appears as a field value or type argument, so a
    nested record shape is not split at its own comma.
    """
    parts, depth, start = [], 0, 0
    for i, ch in enumerate(text):
        if ch in "[({":
            depth += 1
        elif ch in "])}":
            depth -= 1
        elif ch == "," and depth == 0:
            parts.append(text[start:i].strip())
            start = i + 1
    parts.append(text[start:].strip())
    return parts


def _split_fn_type(name: str) -> tuple[list[str], str] | None:
    """`"(Int, Str) -> Bool"` -> `(["Int", "Str"], "Bool")`, else None.

    Only a *leading* parenthesised list followed by `->` is a function type;
    the `->` must be at paren/bracket depth 0 so that a nested function type
    (`(Int) -> ((Str) -> Bool)`) does not split at the wrong arrow.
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
                params = _split_top_level(inner) if inner else []
                return params, rest[2:].strip()
    return None


def format_type(head: str | None, args: list[str]) -> str | None:
    """The inverse of `parse_type`: rebuild a type from head + arguments."""
    if head is None:
        return None
    if head == FN_HEAD:
        *params, returns = args
        return f"({', '.join(params)}) -> {returns}"
    if not args:
        return head
    return f"{head}[{', '.join(args)}]"


def _scrutinee_spec(types: dict, scrutinee_t: str | None) -> dict | None:
    """The declared-type spec a `match` reads its arm payloads off.

    The table is keyed by the type's whole spelling, which answers for every
    non-generic scrutinee and for nothing else. Item 516 slice 3's provided
    `Aggregate[T]` / `Answer[T]` are only ever written APPLIED, so a plain
    lookup would leave every arm over one binding an unknown-typed value - and
    an unknown type unifies with whatever the arm has to produce, which is how
    `Split(d) => d` would compile in a function returning `T`. That is the
    total projection `Aggregate[T] -> T` design note 543 section 3 says does
    not exist, so the provided types are resolved here.

    A user generic variant resolves the same way (issue #2402): `Mb[Int]`
    reads `Jj`'s payload as `Int` through `applied_variant_spec`. Before it,
    every arm over an applied user generic bound an unknown-typed value, so
    `Jj(x) => x` compiled in a function returning `Str` over an `Mb[Int]`.
    """
    spec = types.get(scrutinee_t or "")
    if spec is not None:
        return spec
    return (applied_variant_spec(scrutinee_t, types)
            or _model_answer.applied_spec(scrutinee_t))


def match_arm_payload(cases_by_name: dict | None, scrutinee_t: str | None,
                      pattern: str) -> str | None:
    """The type an arm's payload binder takes, or None when it is unknown.

    The mirror of `lower._arm_payload_type`, which lowering already uses to
    bind the payload — the two must agree, or a match arm binds a value whose
    type the checker does not know. A user variant (and the provided
    `Aggregate[T]`/`Answer[T]`, resolved by `_scrutinee_spec`) answers from
    its case table, passed in already indexed by name so a match stays
    O(arms + cases) rather than O(arms x cases). The built-in `Opt`/`Result`
    have no case table at all — they are not declared anywhere — so their
    payloads come from the scrutinee's type arguments: `Opt[T]`'s `Some` binds
    `T`, `Result[T, E]`'s `Ok` binds `T` and `Err` binds `E`.

    Without the built-in half, every arm over an `Opt`/`Result` bound ⊥, the
    arm's body inferred ⊥, and `join` then erased the *other* arm's type too
    (`Ok(v) => "x", Err(e) => e` inferred ⊥ rather than `Str`), which is how
    issue #1909's `Some(e) => e.key` lost the `List[Str]` that the empty `[]`
    arm's `List[Never]` was supposed to widen to."""
    if cases_by_name is not None:
        payload = cases_by_name.get(pattern)
        if payload is not None:
            return payload
    head, args = parse_type(scrutinee_t)
    if head == "Opt" and pattern == "Some" and args:
        return args[0]
    if head == "Result" and len(args) == 2:
        if pattern == "Ok":
            return args[0]
        if pattern == "Err":
            return args[1]
    return None


def parse_type(name: str | None) -> tuple[str | None, list[str]]:
    """"List[Row]" -> ("List", ["Row"]); "Str" -> ("Str", []).

    A function type normalises to `(FN_HEAD, [param..., return])`, which is
    what lets the rest of the algebra treat it as an ordinary type
    application (`format_type` puts the surface spelling back).
    """
    if not name:
        return None, []
    fn = _split_fn_type(name.strip())
    if fn is not None:
        params, returns = fn
        return FN_HEAD, params + [returns]
    if "[" not in name or not name.endswith("]"):
        return name, []
    head, _, rest = name.partition("[")
    return head, _split_top_level(rest[:-1])


#: The heads that spell a function type. `parse_type` normalises the arrow
#: spelling to `FN_HEAD`; the generic `Fn[...]` spelling keeps its own head,
#: and taint.py already treats that head as a function type when it decides
#: whether a closure carries a secret. Both spellings name a callable VALUE,
#: so a binder of either must not be judged a call that fell through to a
#: same-named module callable (#1823).
_FUNCTION_TYPE_HEADS = frozenset((FN_HEAD, "Fn"))


def is_function_type(name: str | None) -> bool:
    """True if `name` is a function type in either spelling.

    `Fn[Int, Int]` compiles on origin/main and the wasm tier's fixtures use
    it, so the two spellings are one type for every decision that asks
    "is this binder the callee?" -- the #2544 guard included.

    `Never` is NOT one of these heads. It is the uninhabited bottom, not a
    function type; the call guards admit it through `_OPEN_CALLABLE_HEADS`
    instead, because a call on a `Never` binder is vacuous and must not be
    read as a fall-through to a module callable."""
    return parse_type(name)[0] in _FUNCTION_TYPE_HEADS


# ------------------------------------------------- structural record types
#
# An anonymous record literal (`let a = { h: "x" }`) has no nominal name to look
# up, so it used to infer as `None` — and an update `{ a | f = e }` on it escaped
# field checking entirely (the wrong-answer-class gap fenced in
# docs/contract-errata.md, "Record updates on receivers with no named type").
# It now infers a STRUCTURAL record type, spelled `{field: Type, ...}` with the
# fields in canonical (sorted) order, so the update is field-checked against the
# literal's own shape.
#
# This spelling lives ONLY inside the checker. Like item 11's `?T` widening
# marker it never reaches the IR: the `record`/`record_update` IR nodes carry no
# type, an inferred `let` type is not emitted, and the emitted `types` table is
# nominal (it filters reserved/synthetic keys). At any *declared* boundary the
# structural type unifies field-wise with the nominal record it meets — the
# `List[Never]` bottom rule falls straight out of the elementwise `compatible`
# recursion, since `Never` is already a wildcard there. `render_type` carries the
# shape verbatim (stripping only the `?T` marker), so a diagnostic reads it back
# as the author wrote it.
#
# "Unifies field-wise with the nominal record it meets" is now a CHECK, not a
# comment: `compatible` resolves the nominal side through the declared-type
# table (`nominal_record_fields`) and compares field sets and field types. It
# used to return True for EVERY structural-vs-anything pair on the theory that
# the boundary would catch a real mismatch; it did not, and a record literal was
# admitted as `Str`, `Bool`, an ADT, `List[Int]`, `(Int) -> Int` and `Int` — in
# both directions. An unresolvable head now fails CLOSED.

def structural_fields(name: str | None) -> dict[str, str | None] | None:
    """`"{a: Int, h: Str}"` -> `{"a": "Int", "h": "Str"}`; None if not one."""
    if not name:
        return None
    name = name.strip()
    if not (name.startswith("{") and name.endswith("}")):
        return None
    inner = name[1:-1].strip()
    if not inner:
        return {}
    fields: dict[str, str | None] = {}
    for part in _split_top_level(inner):
        key, sep, val = part.partition(":")
        if not sep:
            continue
        fields[key.strip()] = val.strip() or None
    return fields


def format_structural(fields: dict[str, str | None]) -> str:
    """Canonical spelling of a structural record type (fields sorted)."""
    body = ", ".join(f"{k}: {fields[k] or 'Any'}" for k in sorted(fields))
    return "{" + body + "}"


# builtin parametric type heads and their exact arity
_GENERIC_ARITY = {"Opt": 1, "List": 1, "Map": 2, "Result": 2}


def check_type_wellformed(filename: str, line: int, type_name: str | None,
                          *, allow_async_param: bool = False,
                          allow_delegate_param: bool = False) -> None:
    """Reject a malformed declared type annotation (a builtin generic head
    used with the wrong number of arguments, e.g. bare `Opt` or `List`).
    Recurses into type arguments. User/nominal heads are not arity-checked.

    `Async[T]` (roadmap item 92) is a *position-restricted* annotation, never
    a value type: it is legal only as the return of a function type, and — in
    v1 — only when that function type is a module `fn` parameter
    (`allow_async_param=True`). Every other declaration site leaves the flag
    False, so an async function type there is refused with a "not yet" hint.

    `Delegate[S]` (roadmap item 442, issue #121) is position-restricted the
    same way: v1 admits it only as a service-method parameter type
    (`allow_delegate_param=True`), so a delegated reference is received for one
    call and cannot be written as a value binding, a return, a field, a config,
    or a module `fn` parameter (docs/design/442-typed-delegation.md §4.1)."""
    _check_type_wf(filename, line, type_name, type_name,
                   allow_async=allow_async_param, in_fn_return=False,
                   allow_delegate=allow_delegate_param)


def _check_type_wf(filename: str, line: int, type_name: str | None,
                   root: str | None, *, allow_async: bool,
                   in_fn_return: bool, allow_delegate: bool = False) -> None:
    if not type_name:
        return
    head, args = parse_type(type_name)
    if head == "Delegate":
        # item 442 (issue #121): `Delegate[S]` is a typed, borrow-confined view
        # of an authority the caller holds, handed to a callee for the duration
        # of one call. Like `Async[T]` it is POSITION-RESTRICTED — v1 admits it
        # only as a service-method parameter — so a delegated reference cannot
        # be stored, returned, or persisted (design §4.1, §10 S1).
        if not allow_delegate:
            raise RevlError(
                filename, line,
                f"`Delegate[S]` is not a value type (`{type_name}`) — it may "
                "only appear as a service-method parameter type",
                hint="a delegated reference is received for the duration of one "
                     "call and cannot be stored, returned, or held in a field "
                     "(item 442, docs/design/442-typed-delegation.md §4.1)",
                code="G1", category="delegation",
            )
        if len(args) != 1:
            raise RevlError(
                filename, line,
                f"`Delegate` takes 1 type argument, got {len(args)} "
                f"(`{type_name}`)",
                hint="write e.g. `Delegate[FileSystem]`, naming the service "
                     "type the delegated reference exposes",
                code="G1", category="delegation",
            )
        # `S` names the delegated surface; it may not itself be a delegation, an
        # async type, or a malformed generic. `allow_delegate` drops to False so
        # a nested `Delegate[Delegate[..]]` is refused here (depth is a separate
        # concern, and v1 never nests the handle inside another type).
        _check_type_wf(filename, line, args[0], root,
                       allow_async=False, in_fn_return=False)
        return
    if head == "Approval":
        # item 246, Decision 3, invariant 5 (non-persistence): `Approval[C]` is
        # produced ONLY by `await approval[C]` and is non-denotable as a written
        # annotation, so it cannot appear in a snapshot, a handoff, a spawn
        # config, or any record/signature that would carry it across the session
        # boundary. A smuggled value fails the session binding at the crossing
        # (the runtime half); this keeps the honest program honest.
        raise RevlError(
            filename, line,
            f"`{type_name}` cannot be written as a type — an `Approval[C]` is "
            "produced only by `await approval[C] { ... }` and cannot be stored, "
            "returned, or persisted",
            hint="thread the approval to its crossing with `emit … with a` in the "
                 "same activation body; it may not cross a snapshot, handoff, or "
                 "spawn boundary (item 246, non-persistence)",
            code="G4", category="approval",
        )
    if head == "Async":
        if not in_fn_return:
            raise RevlError(
                filename, line,
                f"`Async[T]` is not a value type (`{type_name}`) — it may only "
                "be the return type of a function type, e.g. "
                "`(List[Msg]) -> Async[Str]`",
                hint="drop the `Async` wrapper here; a first-class async result "
                     "is carried by a function type's return, not by a value "
                     "(docs/design/async-function-values.md)",
                code="A1", category="async-propagation",
            )
        if not allow_async:
            raise RevlError(
                filename, line,
                f"an async function type (`{root}`) is only supported as a "
                "module `fn` parameter in v1, not in this position",
                hint="declare the async callback as a parameter of a top-level "
                     "`fn`, e.g. `fn agent_loop(…, complete: (List[Msg]) -> "
                     "Async[Str]) -> Str` (docs/design/async-function-values.md)",
                code="A1", category="async-propagation",
            )
        if len(args) != 1:
            raise RevlError(
                filename, line,
                f"`Async` takes 1 type argument, got {len(args)} (`{type_name}`)",
                hint="write e.g. `Async[Str]`",
            )
        # inside the wrapped T, `Async` may not appear again.
        _check_type_wf(filename, line, args[0], root,
                       allow_async=False, in_fn_return=False)
        return
    if head in ("Criterion", "Guard"):
        # roadmap item 441 / issue #120 (L4,
        # docs/design/458-termination-language-surface.md §2.1, §3): the two
        # termination markers are builtin type heads with no constructor. The
        # ONLY position that admits one is a service-operation return, where
        # `service()` (parser) has already ERASED it to `Opt[Bool]` before this
        # pass runs — so by the time a `Criterion`/`Guard` head reaches here it
        # is in some OTHER position (a `let` annotation, a record field, a
        # parameter, a nested/`List[Criterion]` argument, an arrow return, or a
        # `Criterion[..]` application that never erased), and every one of those
        # is refused. This is what keeps the marker honest: the type names an
        # obligation on the provider, and nothing an agent writes can conjure the
        # obligation onto an unchecked method or fabricate a value of the type.
        kind = "criterion" if head == "Criterion" else "guard"
        raise RevlError(
            filename, line,
            f"`{type_name}` is a termination {kind} marker, not a value type — it "
            f"may appear ONLY as the return type of a service operation "
            f"(`fn done() -> {head}`), where it erases to `Opt[Bool]`",
            hint=f"a {kind} is declared on the service so every provider is held to "
                 f"it (L1); it has no constructor, no alias and no first-class value "
                 f"— write `Opt[Bool]` for a plain optional "
                 f"(docs/design/458-termination-language-surface.md)",
            code="L4", category="termination",
        )
    arity = _GENERIC_ARITY.get(head or "")
    if arity is None and head in _CONFIG_DATA_SCALARS:
        # issue #2963: a builtin scalar is not parametric, so a written
        # application (`Int[Str]`) has no meaning; it used to type through with
        # the head read as `Int` and the written arguments dropped.
        arity = 0
    if arity is not None and len(args) != arity:
        if arity == 0:
            hint = (f"`{head}` is a builtin scalar and takes no type "
                    f"arguments; write `{head}`")
        else:
            example = {"Opt": "Opt[Int]", "List": "List[Int]",
                       "Map": "Map[Str, Int]", "Result": "Result[Int, Str]"}[head]
            hint = f"write e.g. `{example}` — a bare `{head}` is not a type"
        raise RevlError(
            filename, line,
            f"`{head}` takes {arity} type argument(s), got {len(args)} "
            f"(`{type_name}`)",
            hint=hint,
        )
    for i, arg in enumerate(args):
        # Only the *immediate* function type's return position may carry an
        # async color: a parameter that is itself a function type drops the
        # permission (higher-order async is a filed follow-up), while a
        # curried return keeps it.
        if head == FN_HEAD:
            is_return = i == len(args) - 1
            _check_type_wf(filename, line, arg, root,
                           allow_async=allow_async and is_return,
                           in_fn_return=is_return)
        else:
            _check_type_wf(filename, line, arg, root,
                           allow_async=False, in_fn_return=False)


# ------------------------------------------------- config is data, not a capability
#
# item 378 (docs/design/378-sync-extern-service-reach.md) asserts "Config is
# static data, not a capability, so the capability gate is untouched". That was
# only a COMMENT. `config_block` parses a field type with the FULL type grammar,
# so `config { handler: (Str) -> Str }` or `config { p: SomeService }` compiled,
# and a provider invoking `config.handler(x)` reached host emission with no
# ticket, no reach attribution, and no `emission[caps]` check: a live callable
# arrives at plug/spawn/load time (or through the embedding API) and is invoked
# past every authority fold. This makes the assertion a CHECK: a config value is
# injected as static data, so its declared type must be built, transitively, out
# of data. Scalars, records/ADTs/aliases, and `Opt`/`List`/`Map` of data are all
# fine, so the legitimate data-config feature (`config { url: Str, retries: Int,
# opts: Options }`) is untouched.
#
# The walk is an ALLOWLIST, not a denylist of two forbidden heads. Enumerating
# "not an arrow, not a service" left `Any` (and `Value`, `Never`, and every
# opaque nominal) passing: none of them is an arrow head or a declared service
# name, none resolves in `type_defs`, and none has type arguments — so the walk
# fell off its own end and admitted the field. `compatible` then treats `Any`
# as a wildcard, so `config.v("payload")` typechecks as a CALL and emits
# `_revl_config['v']('payload')`: a live callable injected at plug/spawn/load
# time is invoked past every authority fold, which is item 378 verbatim. A head
# that is not *provably* data is now refused, so a new denotable type cannot
# reopen the hole merely by not being on a list.

_CONFIG_DATA_HINT = (
    "a config field must be static data (a scalar, or a record/list/Opt of "
    "data); an arrow type / a service cannot be a config field, because config "
    "is not a capability channel (item 378)"
)

# Every head a config field may reach. Anything else is refused: a config value
# is deserialised from a static table, so its type must name a shape that table
# can hold.
_CONFIG_DATA_SCALARS = {"Int", "Int32", "Float", "Str", "Bool", "Bytes", "Unit"}
_CONFIG_DATA_CONTAINERS = {"Opt", "List", "Map", "Result"}
# The erased/dynamic and bottom types. Each is a `compatible` wildcard in at
# least one direction, so admitting one as a config field would hand the body a
# value of *any* runtime shape — a callable included — with no refusal left
# downstream. `Never` is additionally uninhabited, so a `Never` config field
# could never be supplied honestly in the first place.
_CONFIG_ERASED = {"Any", "Value", "Never"}


def check_config_field_is_data(filename: str, line: int, field_name: str,
                               owner: str, type_name: str | None, *,
                               service_names: set[str],
                               type_defs: dict) -> None:
    """Refuse a config field whose declared type can carry a live callable or a
    capability. `service_names` is the set of declared `service` names; each
    entry of `type_defs` is a lowered type-table shape
    (`{"kind": "record", "fields": {name: type}}` or
    `{"kind": "variant", "cases": [{"name":…, "payload":…}]}`), used to resolve a
    nominal record/ADT/alias into its component types."""
    _walk_config_type(filename, line, field_name, owner, type_name, type_name,
                      service_names=service_names, type_defs=type_defs,
                      visited=frozenset(), tparams=frozenset())


def _config_data_error(filename: str, line: int, field_name: str, owner: str,
                       root: str | None, offender: str) -> RevlError:
    return RevlError(
        filename, line,
        f"config field `{field_name}` of {owner} has type `{root}`, which "
        f"reaches {offender}; a config field must be static data",
        hint=_CONFIG_DATA_HINT,
        code="G4", category="config-data",
    )


def _is_type_expression(name: str | None, type_defs: dict,
                        tparams: frozenset) -> bool:
    """Is this "case name" actually an alias RHS rather than a nullary tag?

    `type Rows = List[Row]` and `type H = (Str) -> Str` both parse into a
    single "case" whose *name* is the aliased type; `type Color = Red | Green`
    parses into nullary tags that name nothing. A spelling that carries type
    arguments, a function arrow, a record shape, a builtin type name, a type
    parameter in scope, or a declared type is the former."""
    if not name:
        return False
    if structural_fields(name) is not None:
        return True
    head, args = parse_type(name)
    return bool(args) or head == FN_HEAD or head in _BUILTIN_TYPE_NAMES \
        or head in tparams or head in type_defs


def _walk_config_type(filename: str, line: int, field_name: str, owner: str,
                      type_name: str | None, root: str | None, *,
                      service_names: set[str], type_defs: dict,
                      visited: frozenset, tparams: frozenset) -> None:
    if not type_name:
        return
    type_name = type_name.strip()

    def walk(target, *, visited=visited, tparams=tparams):
        _walk_config_type(filename, line, field_name, owner, target, root,
                          service_names=service_names, type_defs=type_defs,
                          visited=visited, tparams=tparams)

    # A structural record literal type `{a: T, ...}` (item 71) carries its field
    # types inline; recurse into each so a smuggled arrow field is caught.
    sfields = structural_fields(type_name)
    if sfields is not None:
        for ftype in sfields.values():
            walk(ftype)
        return
    head, args = parse_type(type_name)
    if head == FN_HEAD:
        raise _config_data_error(filename, line, field_name, owner, root,
                                 "an arrow (function) type")
    if head in service_names:
        raise _config_data_error(filename, line, field_name, owner, root,
                                 f"the service `{head}`")
    if head in tparams:
        # A type parameter of the record/ADT currently being resolved
        # (`type Box[T] = { v: T }` reached from `config { b: Box[Int] }`). Its
        # binding is the type argument at the use site, which this walk visits
        # in its own right, so the parameter itself carries nothing.
        return
    if head in _CONFIG_DATA_CONTAINERS or head in _CONFIG_DATA_SCALARS:
        for arg in args:
            walk(arg)
        return
    info = type_defs.get(head or "")
    if info is None:
        # Not a scalar, not a container, not a declared record/ADT/alias, not a
        # type parameter in scope: nothing here proves the field is data, so the
        # walk refuses rather than falling off its end (item 378).
        offender = (f"the erased type `{head}`" if head in _CONFIG_ERASED
                    else f"the opaque type `{head}`")
        raise _config_data_error(filename, line, field_name, owner, root,
                                 offender)
    # A nominal record/ADT/alias: resolve it and walk its component types.
    # Guard against a recursive type (`type Tree = Node(Tree)`) with the
    # visited set (a cycle through data heads is still data).
    if head not in visited:
        child_visited = visited | {head}
        child_tparams = frozenset(info.get("params") or ())
        if info.get("kind") == "record":
            for ftype in (info.get("fields") or {}).values():
                walk(ftype, visited=child_visited, tparams=child_tparams)
        else:
            for case in info.get("cases") or []:
                # A variant case carries either a parenthesised payload
                # (`Hit(Row)`) or, for an alias RHS (`type Rows = List[Row]`),
                # the target type spelled as the sole case name. A NULLARY tag
                # (`type Color = Red | Green`) carries no data at all, so it is
                # not a type to walk — telling the two apart matters now that an
                # unresolvable head is refused instead of ignored.
                payload = case.get("payload")
                if payload is not None:
                    walk(payload, visited=child_visited, tparams=child_tparams)
                    continue
                name = case.get("name")
                if _is_type_expression(name, type_defs, child_tparams):
                    walk(name, visited=child_visited, tparams=child_tparams)
    # A user generic head carries data in its type arguments too; walk them with
    # the OUTER type-parameter scope (they are written at this use site).
    for arg in args:
        walk(arg)


# ------------------------------------------------- type parameters
#
# A `fn`/`extern` signature declares type parameters two ways, both feeding the
# same machinery. Implicitly: a single-uppercase name that is not a declared
# type (`fn id(x: T) -> T`). Explicitly (roadmap item 6): a `[T, U]` list after
# the name (`fn id[T](x: T) -> T`, `fn first[Elem](xs: List[Elem]) -> Elem`),
# which is a strict superset — it can name a parameter the single-uppercase
# heuristic would miss, and states intent. Marking those names *once*, when the
# signature table is built, is what lets the rest of the checker stop guessing:
#
#   - a marked name (`?T`) is a wildcard inside the fn's own body, where it is
#     genuinely universally quantified, and is unified against the actual
#     argument at every call site;
#   - an unmarked single-uppercase name is an ordinary nominal type and is
#     checked like any other, so `type S = A | B` is no longer silently
#     unchecked everywhere merely for being one letter long.
#
# The marker never leaves the checker: the IR carries the author's spelling,
# and `render_type` strips it before any diagnostic is rendered.

_TPARAM = "?"


# item 386, Stage 2: the poison sentinel. When a component-body statement's
# type-check raises a definite mismatch (T1/T2), the statement-boundary recovery
# in `lower.py` records that ONE diagnostic and, for a binding form, binds the
# failed value to `POISON` in the type environment before resuming at the next
# statement. `POISON` is ABSORBING (every algebra operation treats it as a
# wildcard, so a type derived from it stays unknown) and SILENT (it is
# compatible with everything in both directions, so no later use of the poisoned
# binding raises a second, fabricated mismatch). A diagnostic is emitted only
# where poison is BORN — the failing statement — never where it PROPAGATES,
# which is exactly what stops one real mismatch from spawning N cascades at every
# later use of the poisoned binding. Like `_TPARAM` and `FN_HEAD`, the spelling
# uses characters no identifier or declared type may contain, so it can never
# collide with a user type and never has to be stripped from a rendered
# diagnostic (poison is silent, so it never reaches one).
POISON = "!poison"


def is_poison(type_name: str | None) -> bool:
    """Is this the Stage-2 poison sentinel (item 386)?"""
    return type_name == POISON


def is_tparam_name(name: str, declared: dict) -> bool:
    """Would `name`, written in a fn signature, be an implicit type parameter?"""
    return len(name) == 1 and name.isupper() and name not in declared


# type heads that always name a concrete type; an explicit `[T]` parameter may
# not shadow one (nor a user-declared type). See `validate_explicit_tparams`.
_BUILTIN_TYPE_NAMES = {
    "Int", "Int32", "Float", "Str", "Bool", "Bytes", "Unit",
    "Opt", "List", "Map", "Result", "Any", "Never",
    # `Value` — the stdlib erased-dynamic type (stdlib/value.rvl, item 180): a
    # reserved builtin so no `[Value]` tparam or `type Value = ...` may shadow
    # the type whose total accessor surface navigates a dynamic IR document.
    "Value",
}


# item 457 S2 (docs/design/457-endpoint-one-definition.md): `Principal` is the
# opaque authorization principal — the value that IS the right to reach
# user-scoped data. It has no revl declaration and no constructor: its sole
# producer is `Auth.validate` (stdlib/auth.rvl), which turns an untrusted
# `Bearer` credential into a `Principal` or an `ApiError`. The name is RESERVED
# (a `type Principal = ...` declaration is refused in lowering) so the opacity
# is a checker invariant, not an accident of "the program happened not to
# declare it" — otherwise a body could mint its own record-shaped `Principal`
# and pass every user-scoped guard without ever authorizing.
PRINCIPAL = "Principal"

#: the admission-refusal hint shown wherever a `Principal` is expected but the
#: value supplied is not one (a dropped `auth.validate`, a `Bearer` passed
#: straight through, a fabricated record). It names the sole producer so the
#: refusal reads as the missing authorization STEP, not a bare type error.
PRINCIPAL_PRODUCER_HINT = (
    "a `Principal` is the only key to user-scoped data and it is opaque — its "
    "sole producer is `Auth.validate` (stdlib/auth.rvl), which turns a `Bearer` "
    "credential into `Result[Principal, ApiError]`. Reach the user data through "
    "that step (`match auth.validate(bearer) { Err(e) => Err(e), Ok(who) => "
    "store.get(who, ...) }`); there is no other way to obtain one"
)


def validate_explicit_tparams(names, declared: dict,
                              filename: str | None, line: int) -> set[str]:
    """Validate an explicit `fn id[T, U](...)` list and return it as a set.

    Shadowing is *rejected*, not silently allowed: a name in `[...]` may not
    collide with a builtin or a user-declared type. revl's implicit-generics
    rule closed exactly the hole where a one-letter name silently wildcarded a
    real `type S = A | B`; letting an explicit `[S]` reopen it — even scoped to
    one body — would resurrect the same "is this the ADT or a type variable?"
    ambiguity. Renaming the parameter is cheap and unambiguous, so we reject
    (docs/generics.md). Duplicates are already caught in the parser; guarded
    here too for programmatically-built decls."""
    seen: set[str] = set()
    for name in names:
        if name in seen:
            if filename:
                raise RevlError(filename, line,
                                f"duplicate type parameter `{name}`")
            continue
        if name in _BUILTIN_TYPE_NAMES or name in declared:
            if filename:
                what = "a builtin type" if name in _BUILTIN_TYPE_NAMES \
                    else "a declared type"
                raise RevlError(
                    filename, line,
                    f"type parameter `{name}` shadows {what}",
                    hint="rename the type parameter — a `[...]` name may not "
                         "collide with a builtin or declared type "
                         "(docs/generics.md)",
                )
            continue
        seen.add(name)
    return seen


def collect_tparams(type_names, declared: dict, explicit=()) -> set[str]:
    """Type parameters mentioned anywhere in these declared types.

    Implicit ones are single-uppercase names that are not declared types. The
    `explicit` set adds names the author declared with `fn id[T](...)`: those
    are type parameters regardless of the single-uppercase heuristic, so an
    author can name one the heuristic would miss (`fn first[Elem](xs:
    List[Elem]) -> Elem`). An explicit name is included even if it never
    appears in a parameter or return, so its mere declaration marks the
    signature generic — exactly the same set the implicit path would build.

    Type-parameter hygiene (roadmap 75(c)): an explicit list turns the
    implicit heuristic OFF for that signature. Declared means declared — with
    `fn f[T](...)`, only `T` is a type parameter; a stray one-letter name
    (`E`) is an ordinary undeclared (opaque nominal) type and is checked like
    any other, so a typo'd name errors where it is used instead of silently
    quantifying and wildcarding at every call site (docs/generics.md)."""
    explicit = set(explicit)
    found: set[str] = set(explicit)
    implicit = not explicit  # `[T]` present => declared means declared

    def walk(name: str | None) -> None:
        if not name:
            return
        head, args = parse_type(name)
        if head and not args and (head in explicit
                                  or (implicit and is_tparam_name(head, declared))):
            found.add(head)
        for arg in args:
            walk(arg)

    for name in type_names:
        walk(name)
    return found


def mark_tparams(type_name: str | None, tparams: set[str]) -> str | None:
    """Rewrite `T` -> `?T` inside a declared type, recursing into arguments."""
    if not type_name or not tparams:
        return type_name
    head, args = parse_type(type_name)
    if head and not args:
        return _TPARAM + head if head in tparams else head
    return format_type(head, [mark_tparams(a, tparams) or a for a in args])


def render_type(type_name: str | None) -> str | None:
    """The author's spelling of a checker-internal type, for diagnostics."""
    return type_name.replace(_TPARAM, "") if type_name else type_name


def fields_hint(fields: dict) -> str:
    """The `fields: ...` hint of a field-listing refusal. A record with no
    fields says so, instead of printing an empty list (issue #3592)."""
    if not fields:
        return "the record declares no fields"
    return f"fields: {', '.join(f'`{f}`' for f in sorted(fields))}"


def unify(param: str | None, actual: str | None, subst: dict,
          types: dict | None = None) -> bool:
    """Match a (marked) parameter type against an argument type, growing
    `subst`. Returns False only on a *definite* conflict; unknowns pass."""
    if param is None or actual is None:
        return True
    head, args = parse_type(param)
    if head and head.startswith(_TPARAM) and not args:
        if _is_wildcard(actual):
            return True  # nothing to learn from an unknown argument
        if parse_type(actual)[0] == "Async":
            # A generic combinator must not smuggle an async color into an
            # expression type through a bound `?T` (item 92 §2); refuse rather
            # than widen. `substitute` therefore can never produce `Async`.
            return False
        prior = subst.get(head)
        if prior is None:
            subst[head] = actual
            return True
        widened = join(prior, actual, types)
        if widened is None:
            return False
        subst[head] = widened
        return True
    ahead, aargs = parse_type(actual)
    if head == "Opt" and args and ahead != "Opt":
        return unify(args[0], actual, subst, types)  # T -> Opt[T] injection
    if head == ahead and len(args) == len(aargs):
        return all(unify(p, a, subst, types) for p, a in zip(args, aargs))
    return compatible(param, actual, types)


def substitute(type_name: str | None, subst: dict) -> str | None:
    """Apply a unifier; type parameters it did not bind keep their marker
    (and so stay wildcards downstream, exactly as before)."""
    if not type_name or not subst:
        return type_name
    head, args = parse_type(type_name)
    if head and not args:
        return subst.get(head, head)
    return format_type(head, [substitute(a, subst) or a for a in args])


def _is_wildcard(name: str | None) -> bool:
    return (
        name is None
        or name in ("Any", "Never")
        or name == POISON            # item 386 Stage 2: absorbing + silent
        or name.startswith(_TPARAM)  # implicit fn type parameter
    )


def nominal_record_fields(type_name: str | None,
                          types: dict | None) -> dict | None:
    """`{field: type}` of a DECLARED nominal record type, else None.

    A generic record resolves at its instantiation: `Box[Int]` against
    `type Box[T] = { v: T }` yields `{v: Int}`, the declared field types with
    the type arguments substituted. A wrong arity, or a head that is not a
    declared record, stays unresolved — and an unresolved head is REFUSED
    where a structural record meets it, never admitted."""
    if not types or not type_name:
        return None
    head, args = parse_type(type_name)
    if not head:
        return None
    spec = types.get(head)
    if not (isinstance(spec, dict) and spec.get("kind") == "record"):
        return None
    fields = spec.get("fields") or {}
    params = list(spec.get("params") or ())
    if not params:
        return fields if not args else None
    if len(args) != len(params):
        return None
    subst = dict(zip(params, args))
    return {name: substitute(ftype, subst) for name, ftype in fields.items()}


def applied_variant_spec(type_name: str | None,
                         types: dict | None) -> dict | None:
    """The variant spec of an APPLIED user generic, payloads substituted.

    The variant half of `nominal_record_fields` (issue #2402): `Mb[Int]`
    against `type Mb[T] = Jj(T) | Nn` yields the `Mb` spec with `Jj`'s payload
    read `Int`. A head that is not a declared generic variant, or a wrong
    arity, is None, so a caller keeps whatever it answered before."""
    if not types or not type_name:
        return None
    head, args = parse_type(type_name)
    spec = types.get(head or "")
    if not (isinstance(spec, dict) and spec.get("kind") == "variant"):
        return None
    params = list(spec.get("params") or ())
    if not params or len(args) != len(params):
        return None
    subst = dict(zip(params, args))
    return {
        **spec,
        "params": [],
        "cases": [{**case, "payload": substitute(case.get("payload"), subst)}
                  for case in spec.get("cases") or []],
    }


def generic_variant_params(adt: str | None, types: dict | None) -> list[str]:
    """The declared type parameters of a user variant, [] for anything else
    (a non-generic variant, a record, the built-in `Opt`/`Result` cases)."""
    spec = (types or {}).get(adt or "")
    if not (isinstance(spec, dict) and spec.get("kind") == "variant"):
        return []
    return list(spec.get("params") or ())


def generic_case_type(name: str, case: dict, params: list[str],
                      arg_t: str | None, types: dict, filename: str | None,
                      line: int) -> str:
    """The type of a generic variant case value built from `arg_t`.

    `Jj(1)` for `type Mb[T] = Jj(T) | Nn` is `Mb[Int]`: the declared payload
    unifies with the argument and binds `T`. A parameter the case does not
    mention (every parameter of a bare `Nn`) is the `Any` placeholder the
    built-in constructors use (`None` is `Opt[Any]`, `Ok(7)` is
    `Result[Int, Any]`), which `join` fills from a sibling and a declared
    boundary accepts. The ADT's parameters get their own markers so they
    cannot be confused with an enclosing generic function's same-named `T`."""
    adt = case["adt"]
    markers = {p: f"{_TPARAM}{adt}.{p}" for p in params}
    payload = substitute(case.get("payload"), markers)
    subst: dict = {}
    if payload and arg_t:
        unify(payload, arg_t, subst, types)
        bound = substitute(payload, subst)
        if filename and not compatible(bound, arg_t, types):
            shown = substitute(bound, {m: p for p, m in markers.items()})
            raise mismatch(filename, line, f"`{name}(...)` payload",
                           shown, arg_t,
                           why=unresolved_nominal_reason(shown, arg_t, types))
    return format_type(adt, [subst.get(markers[p]) or "Any" for p in params])


def unresolved_nominal_reason(expected: str | None, actual: str | None,
                              types: dict | None) -> str | None:
    """Why a record literal meeting an undeclared nominal is not a mismatch.

    `actual` must be a structural record. That is the whole point: a record
    literal states a shape, so "the types disagree" is a claim about a
    comparison this compilation never made. A scalar meeting an opaque nominal
    is the documented opposite case and stays an ordinary mismatch: an
    undeclared name (and a name written in an arrow annotation, which never
    quantifies) is an ordinary opaque nominal that unifies with nothing, which
    is what makes a one-letter typo in a signature fail (docs/generics.md,
    docs/contract-errata.md). `f(1)` against `(x: Q) -> Q` is a real T1.

    `compatible` cannot tell "checked and refused" from "there was nothing to
    check": it fails closed on an unresolved nominal head, so a structurally
    exact record returned for a type declared in another file was reported as a
    mismatch of a type the checker never saw (issue 844). Returning a reason
    here lets the caller report the actual situation instead.

    The record literal need not be at the top of the type. `Opt[Row]` against
    `{n: Int, name: Str}` is the same unchecked comparison one level down (the
    declared `Opt[Known]` equivalent is CLEAN), so the search DESCENDS the way
    `compatible` descends and names the nominal at the position the checker
    actually reached — see `_unresolved_nominal_reason`.
    """
    if not types:
        return None
    return _unresolved_nominal_reason(expected, actual, types)


def _undeclared_nominal_head(type_name: str | None, types: dict) -> str | None:
    """The undeclared nominal name `type_name` is headed by, else None.

    A builtin head, a declared type, an implicit type parameter (`?T`) and the
    reserved-opaque names are all "not a missing declaration": `Principal` has
    its own dedicated producer hint and poison never reaches a diagnostic.
    """
    head, _ = parse_type(type_name)
    if not head or not head[:1].isupper():  # not a type name (see FN_HEAD)
        return None
    if head in _BUILTIN_TYPE_NAMES or head in types or head.startswith(_TPARAM):
        return None
    if head == PRINCIPAL or is_poison(head):
        return None
    return head


def _unresolved_nominal_reason(expected: str | None, actual: str | None,
                               types: dict) -> str | None:
    """Walk `expected`/`actual` as `compatible` does, blaming the position it
    reached an undeclared nominal at.

    The descent has to MIRROR `compatible`'s, not merely find a nominal
    anywhere in the expected type, or the reason would name a position the
    checker never compared. `Opt[Row]` against a bare record literal is the
    `T -> Opt[T]` injection, which `compatible` reduces to `Row` against that
    record (and the declared `Opt[Known]` equivalent is CLEAN, so the descent
    agrees); `Opt[Row]` against `Opt[U]` is the elementwise rule; any other
    same-head application (`List[Row]`, `Map[Str, Row]`) recurses elementwise
    through the tail rule. The `Never` and wildcard rules are `compatible`'s
    first two, and neither can reach a nominal: they decide without comparing.

    A reason needs a STRUCTURAL record at the compared position — the scalar
    case is the documented opposite and stays `T1` (see
    `unresolved_nominal_reason`). An arrow needs no branch: `compatible` walks
    its parameter and return positions too, but those are only ever written as
    annotations and a structural record cannot be written as one.
    """
    head = _undeclared_nominal_head(expected, types)
    if head is not None and structural_fields(actual) is not None:
        return f"`{head}` has no declaration in this compilation"
    # `compatible`'s record rule resolves a declared NOMINAL record — including
    # a generic instantiation, `Box[Row]` against `type Box[T] = { v: T }`
    # giving `{v: Row}` — and then compares the fields. Follow it: a bare
    # record meeting `Box[Row]` is the same unchecked comparison one level
    # down (the `Box[Known]` equivalent is CLEAN). A differing field SET is the
    # genuine mismatch `compatible` refuses on, so it yields no reason.
    e_struct = structural_fields(expected)
    a_struct = structural_fields(actual)
    if e_struct is None and a_struct is not None:
        e_struct = nominal_record_fields(expected, types)
    elif a_struct is None and e_struct is not None:
        a_struct = nominal_record_fields(actual, types)
    if e_struct is not None and a_struct is not None:
        if set(e_struct) != set(a_struct):
            return None
        for key, e_field in e_struct.items():
            reason = _unresolved_nominal_reason(
                e_field, a_struct[key], types)
            if reason is not None:
                return reason
        return None
    ehead, eargs = parse_type(expected)
    ahead, aargs = parse_type(actual)
    if ehead == "Opt":
        inner = eargs[0] if eargs else None
        if ahead == "Opt":
            return _unresolved_nominal_reason(
                inner, aargs[0] if aargs else None, types)
        return _unresolved_nominal_reason(inner, actual, types)
    if ehead == "Async" and ahead != "Async":
        return _unresolved_nominal_reason(
            eargs[0] if eargs else None, actual, types)
    if ehead is not None and ehead == ahead and len(eargs) == len(aargs):
        for e, a in zip(eargs, aargs):
            reason = _unresolved_nominal_reason(e, a, types)
            if reason is not None:
                return reason
    return None


def compatible(expected: str | None, actual: str | None,
               types: dict | None = None) -> bool:
    """May a value of type `actual` flow into a position typed `expected`?

    `types` is the declared-type table, when the caller has one. It is what
    lets a STRUCTURAL record type (`{id: Int}`, item 71) be resolved against
    the nominal record it meets. Without it a structural type meeting anything
    but another structural type is refused: the pre-fix `return True` there was
    a two-way unchecked cast reachable from any unannotated expression
    position (F3), admitting a record literal as `Str`, `Bool`, an ADT,
    `List[Int]`, `(Int) -> Int` and `Int`, and admitting a scalar into a
    structural field. Fail closed, and give every real boundary the table."""
    # `Never` is the checker's inferred BOTTOM (`List[Never]` for `[]`,
    # `Map[Str, Never]` for `Map.empty()`), and it used to sit in `_is_wildcard`
    # beside `Any`, which made it launder in BOTH directions: `pub fn nv(x:
    # Never) -> Int { return x }` admitted `nv("s")`, and the same hole one
    # level down admitted a `List[Int]` into a `List[Never]` parameter and then
    # read its elements out as anything. That is the F3 unchecked cast under a
    # different spelling. A bottom is one-way: it flows OUT of a `Never`
    # position into any other (vacuously, since nothing inhabits it), and
    # NOTHING flows in. So the bottom keeps every inferred spelling denotable
    # and usable (`let xs: List[Int] = []` and a written `Map[Str, Never]`
    # receiver still check, and a value-type mismatch under one still reports
    # the specific mismatch) while the laundering direction is refused.
    # `Any`/`Value` keep their documented two-way laundering (item 180), so an
    # `Any` on the actual side still flows in.
    if parse_type(expected)[0] == "Never" and not _is_wildcard(actual):
        return False
    if _is_wildcard(expected) or _is_wildcard(actual):
        return True
    # `Value` is the stdlib erased-dynamic type (stdlib/value.rvl, roadmap item
    # 180): the runtime union of every host-representable shape (record / list /
    # scalar / null). Any concrete value flows INTO a `Value` position (it is
    # boxed into the host's dynamic representation), and a `Value` flows OUT into
    # any typed position (the total accessors are the checked exits). So — like
    # `Any`, but a NAMED, reusable type with a documented accessor surface — it
    # is compatible with anything in both directions. Narrower than adding it to
    # `_is_wildcard`: this touches value-flow compatibility only, leaving tparam
    # unification and inference joins to treat `Value` as the ordinary nominal
    # it is. A `List[Value]` / `Opt[Value]` reaches this rule elementwise via the
    # same-head recursion below, so a container of dynamic values is admitted too.
    if parse_type(expected)[0] == "Value" or parse_type(actual)[0] == "Value":
        return True
    if expected == actual:
        return True
    e_struct = structural_fields(expected)
    a_struct = structural_fields(actual)
    # A structural record meets a NOMINAL record field-wise (item 71). That is
    # the ONE mixed case that may be admitted, and it needs the declared-type
    # table to resolve the nominal's fields; resolution is one-sided on purpose,
    # so two *nominal* records never become structurally interchangeable.
    if e_struct is not None and a_struct is None:
        a_struct = nominal_record_fields(actual, types)
    elif a_struct is not None and e_struct is None:
        e_struct = nominal_record_fields(expected, types)
    if e_struct is not None and a_struct is not None:
        # Two record shapes unify field-wise: the same field set, each value
        # type compatible (the `List[Never]` bottom rule is the elementwise
        # recursion, `Never` being a wildcard).
        if set(e_struct) != set(a_struct):
            return False
        return all(compatible(e_struct[k], a_struct[k], types) for k in e_struct)
    # An unresolved mixed case falls through to the head algebra below. A
    # structural type's canonical spelling (`{a: Int}`) is its own head with no
    # arguments, so it matches no scalar, container, arrow or ADT head and the
    # tail returns False — while `Opt`/`Async` on the *expected* side still get
    # their injection/coercion rules first, and can reach the record inside.
    ehead, eargs = parse_type(expected)
    ahead, aargs = parse_type(actual)
    if ehead == "Float" and ahead == "Int":
        return True  # numeric widening
    # Int32 widens losslessly into Int and (through Int) into Float. Both are
    # implicit at value-flow positions; the reverse (Int -> Int32) can lose
    # bits and is refused here, so it must be spelled `.to_int32()`
    # (docs/arithmetic.md, "Sized integers").
    if ehead in ("Int", "Float") and ahead == "Int32":
        return True
    if ehead == "Async":
        # `Async[T]` appears only as an *expected* return type (wellformedness
        # confines it to a function-type return). A sync value coerces in — a
        # non-suspending function is a degenerate async one — so
        # `compatible("Async[T]", actual)` reduces to `compatible(T, actual)`.
        # The reverse (`compatible("T", "Async[U]")`) is a head mismatch and
        # falls through to `False` below: async never silently flows into sync.
        # Two async returns (`Async[T]` vs `Async[U]`) meet elementwise via the
        # generic same-head rule at the tail of this function.
        if ahead != "Async":
            return compatible(eargs[0] if eargs else None, actual, types)
    if ehead in _FUNCTION_TYPE_HEADS and ahead in _FUNCTION_TYPE_HEADS:
        # A function value flows where a function type is expected only if it
        # accepts everything that position will pass it and returns something
        # the position can use: parameters contravariant, result covariant.
        # The generic elementwise rule below would make parameters covariant,
        # which accepts `(Int) -> X` where `(Float) -> X` is required and then
        # hands the callee a Float. Both spellings of a function type are one
        # type here: `(Int) -> Str` and `Fn[Int, Str]` parse to the same
        # `[param..., return]` shape and meet each other (#2544).
        #
        # BOTH sides have to be function types for this rule to own the pair.
        # A one-sided pair is not a function flow: an expected `Opt[?T]` with a
        # function actual is the ordinary `T -> Opt[T]` injection, and a
        # function expected with a non-function actual is not a function value
        # at all. Owning either here refused the injection direction that the
        # `Opt` rule below admits, so those pairs fall through to it. Because
        # the test names both heads, the two spellings of one function type
        # still meet each other in either direction.
        if len(eargs) != len(aargs):
            return False
        return (all(compatible(a, e, types) for e, a in zip(eargs[:-1], aargs[:-1]))
                and compatible(eargs[-1], aargs[-1], types))
    if ehead == "Opt":
        einner = eargs[0] if eargs else None  # bare `Opt` degrades to wildcard
        if ahead == "Opt":
            return compatible(einner, aargs[0] if aargs else None, types)
        return compatible(einner, actual, types)  # T -> Opt[T] injection
    if ehead == ahead and len(eargs) == len(aargs):
        return all(compatible(e, a, types) for e, a in zip(eargs, aargs))
    return False


def _fill_unknown_args(keep: str | None, other: str | None) -> str | None:
    """`keep` with every type argument that is only the UNRESOLVED placeholder
    `Any` replaced by `other`'s argument in the same position.

    A lone builtin constructor cannot name the parameter its sibling fixes:
    `Ok(7)` types as `Result[Int, Any]` and `Err(1)` as `Result[Any, Int]` (see
    the constructor typing in `infer`), because neither call mentions the other
    parameter. `join` returns one side WHOLESALE when the two are `compatible`,
    so `ok ? Ok(7) : Err(1)` used to join to `Result[Int, Any]` -- the first
    side's unresolved slot, kept -- and an `Err(e)` arm then bound `e: Any`,
    where `0 - e` is refused ("operand of `-` expects `Int`, got `Any`").
    Filling the placeholder from the side that DID resolve it is the join of
    the two, position by position: `Result[Int, Int]`. `Opt` never showed this
    because it has a single parameter, so `Some(5)` and `None` resolve it.

    Only the literal `Any` placeholder is filled, and only where the sibling
    resolved that position. `Never` is the bottom and `widen_bottom` owns
    filling it; POISON is absorbing and must stay; a `$`-prefixed implicit fn
    type parameter belongs to the function; and `Value` (item 180) is a REAL
    dynamic type rather than a placeholder, so narrowing it to a concrete type
    would refuse programs this checker admits today."""
    keep_head, keep_args = parse_type(keep)
    other_head, other_args = parse_type(other)
    if keep_head != other_head or len(keep_args) != len(other_args):
        return keep
    filled = []
    changed = False
    for arg, other_arg in zip(keep_args, other_args):
        if arg == "Any" and other_arg != "Any":
            filled.append(other_arg)
            changed = True
            continue
        inner = _fill_unknown_args(arg, other_arg)
        filled.append(inner)
        changed = changed or inner != arg
    return format_type(keep_head, filled) if changed else keep


def join(a: str | None, b: str | None, types: dict | None = None) -> str | None:
    """Common type of two branches, or None when unknown."""
    if a is None or b is None:
        return None
    if compatible(a, b, types):
        return _fill_unknown_args(a, b)
    if compatible(b, a, types):
        return _fill_unknown_args(b, a)
    return None


def widen_bottom(declared: str | None, actual: str | None,
                 types: dict | None = None) -> str | None:
    """Widen a binding whose type still carries the checker's inferred BOTTOM.

    `var m = Map.empty()` types `m` as `Map[Str, Never]` and `var xs = []` as
    `List[Never]`: the accumulator idiom names its element type at the first
    reassignment, not at the declaration. `Never` is one-way (nothing flows
    into a bottom), so `m = m.set(k, 1)` is not a `compatible` flow. It is the
    point where the element type is LEARNED, exactly as `builtin_check` learns
    it for a bottom-typed receiver.

    Returns the widened type when `actual` only fills bottoms in `declared`
    (same head, same arity, every non-bottom position still compatible), else
    None so the caller reports the mismatch. This is deliberately NOT `join`:
    join would also widen `Int` to `Float`, which is a real refusal at an
    assignment."""
    if not declared or not actual:
        return None
    if declared == "Never":
        return actual
    # A structural record declaration has no parsed head/args to recurse into:
    # `var svc = { name: n, methods: [] }` declares
    # `{name: Str, methods: List[Never]}`, and the accumulator that names the
    # element type at its first reassignment (`svc = <a SvcD>`) was refused
    # where `var m = Map.empty()` is admitted — the same rule, one level in.
    # Field-wise, with the same "only bottoms may be filled" test.
    d_fields = structural_fields(declared) or nominal_record_fields(declared, types)
    a_fields = structural_fields(actual) or nominal_record_fields(actual, types)
    if d_fields is not None and a_fields is not None:
        if set(d_fields) != set(a_fields):
            return None
        filled: dict[str, str | None] = {}
        grew_field = False
        for k, d in d_fields.items():
            a = a_fields[k]
            inner = widen_bottom(d, a, types)
            if inner is not None and inner != d:
                filled[k] = inner
                grew_field = True
            elif compatible(d, a, types):
                filled[k] = d
            else:
                return None
        return format_structural(filled) if grew_field else None
    dhead, dargs = parse_type(declared)
    ahead, aargs = parse_type(actual)
    if not dargs or dhead != ahead or len(dargs) != len(aargs):
        return None
    widened: list[str] = []
    grew = False
    for d, a in zip(dargs, aargs):
        inner = widen_bottom(d, a, types)
        if inner is not None and inner != d:
            widened.append(inner)
            grew = True
        elif compatible(d, a, types):
            widened.append(d)
        else:
            return None
    return format_type(dhead, widened) if grew else None


#: the hint for `T-UNRESOLVED` (issue 844). The fix is not at the call site -
#: nothing about the expression is wrong - so it names the missing declaration.
_UNRESOLVED_HINT = (
    "a record literal is checked against its declared shape, so this "
    "compilation needs the declaration: declare the type here, or name the file "
    "that declares it in the same `revl compile` invocation"
)


def record_repair(filename: str, line: int, expected: str,
                  missing: list, extra: list) -> dict:
    """The repair a record-literal shape refusal carries (issue #2845).

    Both check positions that construct this refusal -- the checker's AST
    check (`check_ast`) and the lowering's IR check (`check_ir`, called from
    `lower`) -- know the declared record's exact field set, so the difference
    is not only a diagnosis: it is the edit. The field names are the ones the
    message names, so the two cannot disagree."""
    edits = []
    if missing:
        noun = "field" if len(missing) == 1 else "fields"
        edits.append(f"add the {noun} "
                     + ", ".join(f"`{name}`" for name in missing))
    if extra:
        noun = "field" if len(extra) == 1 else "fields"
        edits.append(f"drop the unknown {noun} "
                     + ", ".join(f"`{name}`" for name in extra))
    return {
        "target": f"{relpath_or_abs(filename)}:{line} record literal for "
                  f"`{expected}`",
        "edit": "; ".join(edits)
                + f" in the literal checked against `{expected}`",
        "reason": "T1: a record literal must carry exactly the fields its "
                  "declared record type declares",
    }


def mismatch(filename: str, line: int, where: str,
             expected: str | None, actual: str | None,
             *, why: str | None = None, extra_hint: str | None = None) -> RevlError:
    """The `T1` "these types disagree" refusal.

    `why` is the exception: it reports a case the checker could not decide
    rather than one it decided against, so it carries its own code
    (`T-UNRESOLVED`) and its own fix. The default keeps every other caller on
    `T1`/`type-mismatch`, byte for byte.

    Issue #2845: the refusal carries the repair the checker knows, when it
    knows one: the two shapes below name the exact next edit. Any other
    mismatch knows the required and the actual type but not the minimal edit,
    so it carries an explicit `known: False` repair instead of omitting the
    field."""
    hint = None
    target = f"{relpath_or_abs(filename)}:{line} {where}"
    repair = None
    ahead, _ = parse_type(actual)
    ehead, _ = parse_type(expected)
    if ahead == "Opt" and ehead != "Opt":
        hint = ("unwrap the optional first: `match` on it, or use `??` "
                "to supply a fallback (syntax-2.0 §2)")
        repair = {
            "target": target,
            "edit": "unwrap the optional at this position: `match` on it, or "
                    "use `??` to supply the fallback",
            "reason": f"T1: the position requires `{render_type(expected)}`, "
                      f"and an `Opt[...]` is not that value",
        }
    elif ehead == PRINCIPAL and ahead != PRINCIPAL:
        # item 457 S2, the authorization admission refusal
        # (docs/design/457-endpoint-one-definition.md, "Authorization"): a
        # `Principal` is the ONLY key to user-scoped data, and it is opaque —
        # `Auth.validate` is its sole producer, no revl body can construct one.
        # So a handler that reaches a `Principal` position with anything else
        # (a `Bearer`, a fabricated record, a value it never authorized) is
        # refused HERE, at admission, naming the missing step. This is stronger
        # than a runtime denial: the only path to a note runs through a value
        # only the auth service mints, so DELETING the `auth.validate` step
        # cannot type-check — it does not merely fail closed at runtime.
        hint = PRINCIPAL_PRODUCER_HINT
        repair = {
            "target": target,
            "edit": "mint the value with `Auth.validate` and pass the "
                    "`Principal` it returns",
            "reason": "T1: a `Principal` is the only key to user-scoped data, "
                      "and `Auth.validate` is its sole producer",
        }
    elif actual == "Unit":
        hint = NO_RESULT_HINT
    if extra_hint is not None:
        hint = f"{hint} — {extra_hint}" if hint else extra_hint
    expected, actual = render_type(expected), render_type(actual)
    if why is not None:
        return RevlError(filename, line,
                         f"{where} expects `{expected}`, got `{actual}`; {why}",
                         _UNRESOLVED_HINT,
                         code="T-UNRESOLVED", category="unresolved-type",
                         expected=expected, actual=actual)
    if repair is None:
        repair = {
            "target": target,
            "reason": f"no minimal edit is known: the position requires "
                      f"`{expected or 'an unknown type'}` and the value is "
                      f"`{actual or 'of unknown type'}`, but the compiler "
                      f"cannot tell which side the author meant to change",
            "known": False,
        }
    return RevlError(filename, line,
                     f"{where} expects `{expected}`, got `{actual}`", hint,
                     code="T1", category="type-mismatch",
                     expected=expected, actual=actual, repair=repair)


def incomparable(filename: str, line: int, op: str,
                 lt: str | None, rt: str | None) -> RevlError:
    """Two operands of `==`/`!=` that have no common type.

    NOT `mismatch`: equality has no expected/actual direction (neither side is
    the position the other must fit), and `mismatch`'s renderer supplies its own
    verb ("... expects `X`, got `Y`"). Composing the two produced the
    ungrammatical "`==` comparison between `Rec0` and expects `{f0: Bool}`, got
    `Rec0`". The `expected`/`actual` fields are still populated (left, then
    right) so the structured consumers that read them off a T1 keep working."""
    left, right = render_type(lt), render_type(rt)
    return RevlError(
        filename, line,
        f"`{op}` cannot compare `{left}` with `{right}` — the operands have "
        "no type in common",
        hint="compare values of the same type, or destructure the two sides "
             "and compare their fields",
        code="T1", category="type-mismatch",
        expected=left, actual=right)


# The implicit numeric widenings `compatible` admits, as unordered pairs.
_WIDENING_PAIRS = frozenset((frozenset(("Int", "Float")),
                             frozenset(("Int32", "Int")),
                             frozenset(("Int32", "Float"))))


def _rank(name: str) -> int:
    """Position on the widening ladder `Int32 -> Int -> Float`."""
    return ("Int32", "Int", "Float").index(name) if name in ("Int32", "Int", "Float") else 3


def nested_widening(lt: str | None, rt: str | None, types: dict | None = None,
                    _depth: int = 0) -> tuple[str, str] | None:
    """The first numeric widening NESTED inside an equality's operands.

    A bare mixed operand (`x == 3.0`, `x: Int`) widens: the frontend marks it
    (lower._mark_equality_widen) and every tier converts it. `compatible`
    recurses elementwise, though, so it also admits the same mix one level
    down: `List[Int] == List[Float]`, `Opt[Int] == Opt[Float]`, a record
    literal with an `Int` in a `Float` field, `Box[Int] == Box[Float]`, and
    `Opt[Float] == Int` through the injection. No marker reaches an element,
    and the tiers disagreed (python true, TypeScript false, go no build), so
    the checker refuses these (issue #2715). Returns the inner `(left,
    right)` pair, or None when the only widening is at the top level."""
    if not lt or not rt or lt == rt or _is_wildcard(lt) or _is_wildcard(rt):
        return None
    deeper = _depth + 1
    l_struct, r_struct = structural_fields(lt), structural_fields(rt)
    if l_struct is not None and r_struct is None:
        r_struct = nominal_record_fields(rt, types)
    elif r_struct is not None and l_struct is None:
        l_struct = nominal_record_fields(lt, types)
    if l_struct is not None and r_struct is not None:
        for key in sorted(set(l_struct) & set(r_struct)):
            hit = nested_widening(l_struct[key], r_struct[key], types, deeper)
            if hit:
                return hit
        return None
    lhead, largs = parse_type(lt)
    rhead, rargs = parse_type(rt)
    if frozenset((lhead, rhead)) in _WIDENING_PAIRS:
        return (lt, rt) if _depth else None
    if lhead in _FUNCTION_TYPE_HEADS or rhead in _FUNCTION_TYPE_HEADS:
        return None
    if lhead == rhead and len(largs) == len(rargs):
        for a, b in zip(largs, rargs):
            hit = nested_widening(a, b, types, deeper)
            if hit:
                return hit
        return None
    # `T` flows into `Opt[T]`: the injected side meets the option's payload.
    if lhead == "Opt" and rhead != "Opt" and len(largs) == 1:
        return nested_widening(largs[0], rt, types, deeper)
    if rhead == "Opt" and lhead != "Opt" and len(rargs) == 1:
        return nested_widening(lt, rargs[0], types, deeper)
    return None


def nested_widening_error(filename: str, line: int, op: str,
                          lt: str | None, rt: str | None,
                          inner: tuple[str, str]) -> RevlError:
    """`==`/`!=` whose operands differ only by a widening inside them."""
    left, right = render_type(lt), render_type(rt)
    a, b = render_type(inner[0]), render_type(inner[1])
    narrow, wide = (a, b) if _rank(a) < _rank(b) else (b, a)
    example = " (`3.0`, not `3`, where a `Float` is meant)" if wide == "Float" else ""
    return RevlError(
        filename, line,
        f"`{op}` cannot compare `{left}` with `{right}`; the `{narrow}` "
        f"inside is not widened to `{wide}` (only a bare operand widens), so "
        "the tiers would not agree on the answer",
        hint=f"compare bare values (a bare `{narrow}` operand widens), or "
             f"build both sides with the same element type{example}",
        code="T1", category="type-mismatch",
        expected=left, actual=right)


def nested_widening_flow_error(filename: str, line: int, where: str,
                               expected: str | None, actual: str | None,
                               inner: tuple[str, str]) -> RevlError:
    """A value whose declared type nests a widening the position needs
    (issue #2937): `List[Int]` into a `List[Float]` slot."""
    want, got = render_type(expected), render_type(actual)
    a, b = render_type(inner[0]), render_type(inner[1])
    narrow, wide = (a, b) if _rank(a) < _rank(b) else (b, a)
    if wide == "Float":
        example = ("build it with `Float` elements (`3.0`, not `3`), or "
                   "convert each element where you mean to")
    else:
        example = (f"build it with `{wide}` elements, or convert each "
                   "element where you mean to (`.to_int()`)")
    return RevlError(
        filename, line,
        f"{where} expects `{want}`, got `{got}`; the `{narrow}` inside is not "
        f"widened to `{wide}` (only a bare value widens), so the tiers would "
        "not agree on the program",
        hint=example, code="T1", category="type-mismatch",
        expected=want, actual=got)


def _site_children(expr, expected: str | None, tenv: dict, types: dict):
    """The parts of a constructor written at a value-flow site, each with the
    type it is held to, or None when `expr` is a value rather than a
    constructor.

    A literal list, record or option is checked against the expected type
    part by part, where each part is its own coercion site (issue #2938);
    only a value that already carries its type (a variable, a field read, a
    call result) has nothing to convert it elementwise. `Opt`'s payload,
    `Result`'s two slots and a plain variant case are entered, so
    `Some(ns)` is judged on `ns`."""
    from .parser import ExprAsset, ExprCall, ExprIf, ExprList, ExprLit, \
        ExprRecord, ExprVar

    if isinstance(expr, ExprLit):
        return []
    ehead, eargs = parse_type(expected)
    if isinstance(expr, ExprList):
        if ehead == "List" and len(eargs) == 1:
            return [(item, eargs[0]) for item in expr.items]
        return []
    if isinstance(expr, ExprRecord) and not isinstance(expr, ExprAsset):
        slots = structural_fields(expected)
        if slots is None:
            slots = nominal_record_fields(expected, types)
        return [(value, slots[name]) for name, value in expr.fields
                if slots and name in slots]
    if isinstance(expr, ExprIf):
        return [(expr.then, expected), (expr.otherwise, expected)]
    if isinstance(expr, ExprCall) and isinstance(expr.callee, ExprVar) \
            and len(expr.args) == 1 and expr.callee.name not in tenv:
        name = expr.callee.name
        if name == "Some" and ehead == "Opt" and len(eargs) == 1:
            return [(expr.args[0], eargs[0])]
        if name in ("Ok", "Err") and ehead == "Result" and len(eargs) == 2:
            return [(expr.args[0], eargs[0] if name == "Ok" else eargs[1])]
        case = (types.get(CASES_KEY) or {}).get(name)
        if case is not None:
            payload = case.get("payload")
            if generic_variant_params(case["adt"], types):
                return None  # its payload type is bound by this very call
            if payload:
                return [(expr.args[0], payload)]
            return []
    return None


def refuse_nested_widening(expr, expected: str | None, actual: str | None,
                           tenv: dict, types: dict, filename: str | None,
                           where: str) -> None:
    """Refuse a value that would need its elements converted (issue #2937).

    `compatible` recurses into type arguments, so a `List[Int]` value is
    admitted where a `List[Float]` is declared (and `Opt[Int]` for
    `Opt[Float]`, a record or a generic record the same way). The widening
    marker sits on one node and cannot reach an element, so nothing converts
    it: python and TypeScript ran the program (TypeScript with `bigint`
    elements where `number` is declared), while go and java did not build.
    Converting would copy every value that crosses a call, `let` or `return`,
    so the checker refuses it, as it does inside `==` (`nested_widening`).
    A constructor written at the site is entered and its parts judged on
    their own."""
    if not filename or not expected or not actual:
        return
    children = _site_children(expr, expected, tenv, types)
    if children is not None:
        for child, child_expected in children:
            if child_expected is None:
                continue
            child_actual = infer_ast(child, tenv, types, None)
            refuse_nested_widening(child, child_expected, child_actual, tenv,
                                   types, filename, where)
        return
    inner = nested_widening(expected, actual, types)
    if inner:
        raise nested_widening_flow_error(
            filename, getattr(expr, "line", 0), where, expected, actual, inner)


def opt_escape_error(filename: str, line: int, what: str, target: str,
                     inner: str | None, alt: str | None = None) -> RevlError:
    """`Opt[T]` reached through as if it were `T`.

    The README's headline guarantee is that `T` flows into `Opt[T]` but never
    silently back out. Rejecting `return o` while accepting `o.n` would let the
    inner type escape one step later, so every *access* through an optional is
    refused here too."""
    target = render_type(target)
    inner_s = render_type(inner) or "the wrapped value"
    hint = (f"unwrap it first — `match` on the optional, or `??` to supply a "
            f"fallback — then {what} on the `{inner_s}`")
    if alt:
        hint += f"; or write `{alt}` to short-circuit and get an `Opt[...]` back"
    hint += " (syntax-2.0 §2)"
    return RevlError(
        filename, line,
        f"{what} on `{target}`: the optional wrapper has no such member — "
        f"`T` flows into `Opt[T]`, never silently back out",
        hint=hint, code="T1", category="null-safety",
    )


def null_error(filename: str, line: int) -> RevlError:
    return RevlError(
        filename, line,
        "`null` has no type in revl — absence is `Opt[T]`",
        hint="use `None` for an absent optional, or restructure with `match`/`??` "
             "(syntax-2.0 §2; `null` remains legal only as a config default)",
        code="T2", category="null-safety",
    )


# ------------------------------------ issue #4161: a call with no result

NO_RESULT_HINT = ("a function declared without a result gives no value: call it "
                  "as a statement in a `fn` body, or as `let _: Unit = f(...)` in "
                  "a component, or declare the result it returns (`-> T`)")


TERNARY_COND_WHERE = "the condition of `? :`"
SCRUTINEE_WHERE = "the operand of `match`"


def call_returns(sig: dict) -> str | None:
    """The type of a call through the signature row `sig`, before any type
    argument is substituted.

    A declaration with no result type returns nothing, and docs/holes.md reads
    it as one written `-> Unit`, so the call has the type `Unit` and every
    check of a known type applies to it. The row says so (`no_result`,
    `lower._signature_table`) rather than this reading `returns is None`: a
    `fn` that declares no result and still writes `return e` has a result the
    declaration does not state, and stays unknown."""
    returns = sig["returns"]
    if returns is None and sig.get("no_result"):
        return "Unit"
    return returns


def _mentions_unit(name: str | None) -> bool:
    """Whether a `Unit` is asked for somewhere in this type, which is what
    makes a call with no result the value the position wants
    (`Ok(note(n))` as a `Result[Unit, Str]`)."""
    if not name or "Unit" not in name:
        return False
    fields = structural_fields(name)
    if fields is not None:
        return any(_mentions_unit(t) for t in fields.values())
    head, args = parse_type(name)
    return head == "Unit" or any(_mentions_unit(a) for a in args)


def no_result_error(filename: str, line: int, where: str, call: str) -> RevlError:
    """`where` needs a value of any type, and `call` has none to give."""
    return RevlError(
        filename, line,
        f"{where} expects a value, got `Unit`: {call} returns no result",
        hint=NO_RESULT_HINT, code="T1", category="type-mismatch",
        expected="a value", actual="Unit")


def _operands(kind: str, op: str | None, name: str | None) -> list:
    """The parts of one expression that need a value of some type, and how a
    refusal names each: the reads `_infer_ast` and `_infer_ir` leave alone when
    a branch with no result makes the type of the part unknown (issue #4161).
    `(part, where, the part whose type it is held to)`."""
    if kind == "bin":
        if op == "??":
            return [("left", "operand of `??`", None)]
        return [("left", f"operand of `{op}`", "right"),
                ("right", f"operand of `{op}`", "left")]
    if kind == "un":
        return [("operand", {"try": "the operand of `try`", "-": "operand of unary `-`"}
                 .get(op, f"operand of `{op}`"), None)]
    if kind == "index":
        return [("index", "the index of `[...]`", None)]
    if kind == "if":
        return [("cond", TERNARY_COND_WHERE, None)]
    if kind == "match":
        return [("scrutinee", SCRUTINEE_WHERE, None)]
    return [("target", f"field access `.{name}`", None)] if kind == "field" else []


# The expressions, AST and IR, that can hand on the missing value of a call.
_HANDS_ON = frozenset((
    "ExprCall", "ExprIf", "ExprMatch", "ExprList", "ExprRecord",
    "fn", "call", "adt", "if", "match", "do", "list", "record"))


def _refuse_no_operand(expr, result: str | None, tenv: dict, types: dict,
                       filename: str) -> None:
    """The parts of `expr` that need a value, after its own rules passed."""
    kind = {"ExprBin": "bin", "ExprUn": "un", "ExprIndex": "index",
            "ExprField": "field"}.get(type(expr).__name__)
    if kind is None or (kind == "field" and result is not None):
        return
    for part, where, peer in _operands(kind, getattr(expr, "op", None),
                                       getattr(expr, "name", None)):
        sub = getattr(expr, part)
        if kind != "field" and type(sub).__name__ not in _HANDS_ON:
            continue
        t = infer_ast(sub, tenv, types)
        if kind == "field":
            _refuse_no_member(expr.name, t, filename, expr.line)
        if no_result_call(sub, t, tenv, types):
            other = getattr(expr, peer) if peer else None
            want = infer_ast(other, tenv, types) if peer else None
            if peer and no_result_call(other, want, tenv, types):
                want = None  # two calls with no result ask nothing of each other
            refuse_no_result(sub, t, tenv, types, filename, where, want)


def _refuse_no_operand_node(node, result: str | None, tenv: dict, types: dict,
                            services: dict, filename: str, line: int) -> None:
    """The lowered-IR twin of `_refuse_no_operand`."""
    kind = node.get("kind")
    if kind == "field" and result is not None:
        return
    for part, where, peer in _operands(kind, node.get("op"), node.get("name")):
        sub = node.get(part)
        if not isinstance(sub, dict) or (
                kind != "field" and sub.get("kind") not in _HANDS_ON):
            continue
        # `_infer_ir` types the branches of an `if` and leaves its condition alone
        t = infer_ir(sub, tenv, types, services, filename if kind == "if" else None, line)
        if kind == "field":
            _refuse_no_member(node.get("name"), t, filename, line)
        if no_result_node(sub, t, tenv, types, services):
            want = infer_ir(node.get(peer), tenv, types, services) if peer else None
            if peer and no_result_node(node.get(peer), want, tenv, types, services):
                want = None
            refuse_no_result_node(sub, t, tenv, types, services, filename, line,
                                  where, want)


def _field_type(expected: str | None, name: str, types: dict) -> str | None:
    """The type field `name` is held to in a record literal for `expected`."""
    if expected is None:
        return None
    fields = structural_fields(expected) or nominal_record_fields(expected, types)
    return (fields or {}).get(name)


def _element_type(expected: str | None) -> str | None:
    head, args = parse_type(expected)
    return args[0] if head == "List" and args else None


def _payload_type(expected: str | None, name: str, types: dict) -> str | None:
    """The type `expected` holds the payload of the constructor `name` to, or
    the payload its declaration states."""
    case = (types.get(CASES_KEY) or {}).get(name) or {}
    head, args = parse_type(expected)
    at = {"Some": ("Opt", 0), "Ok": ("Result", 0), "Err": ("Result", 1)}.get(name)
    if at is not None and at[0] == head and len(args) > at[1]:
        return args[at[1]]
    params = generic_variant_params(case.get("adt"), types)
    if params and case["adt"] == head and len(args) == len(params):
        return substitute(case.get("payload"), dict(zip(params, args)))
    return case.get("payload")


def _parts(expr, expected: str | None, tenv: dict, types: dict) -> list | None:
    """The elements of a list literal, the fields of a record literal or the
    payload of a constructor, AST or lowered IR: `(part, the type `expected`
    holds it to, how a refusal names it)`. None for any other expression."""
    node = expr if isinstance(expr, dict) else None
    kind = node.get("kind") if node is not None else type(expr).__name__
    if kind in ("list", "ExprList"):
        items = (node.get("items") or []) if node is not None else expr.items
        want = _element_type(expected)
        return [(e, want, f"element of `{expected}`") for e in items]
    if kind in ("record", "ExprRecord"):
        fields = (node.get("fields") or []) if node is not None else expr.fields
        return [(v, _field_type(expected, name, types), f"field `{name}` of `{expected}`")
                for name, v in fields]
    if kind not in ("adt", "call", "ExprCall"):
        return None
    if node is None:
        name = getattr(expr.callee, "name", None) \
            if type(expr.callee).__name__ == "ExprVar" else None
        name, args = (None if name in tenv else name), expr.args
    else:
        callee = node.get("callee") if isinstance(node.get("callee"), dict) else {}
        name = node.get("case") if kind == "adt" else (
            callee.get("name") if callee.get("kind") == "var" else None)
        args = node.get("args") or []
    if kind != "adt" and (not args or name not in (types.get(CASES_KEY) or {})):
        return None
    return [(a, _payload_type(expected, name, types), f"`{name}(...)` payload")
            for a in args[:1]]


def _carries(param: str | None, returns: str | None) -> bool:
    """Whether a type parameter of `param` is also in `returns`: the call's
    type then says what the argument was."""
    marks = re.compile(re.escape(_TPARAM) + r"\w+")
    return bool(set(marks.findall(param or "")) & set(marks.findall(returns or "")))


def _handed_on(sig: dict | None, args: list) -> list:
    """The arguments a generic call hands on in its result (`id(note(n))`)."""
    return [a for p, a in zip((sig or {}).get("params") or (), args)
            if _carries(p, sig["returns"])]


def no_result_call(expr, t: str | None, tenv: dict, types: dict,
                   expected: str | None = None) -> str | None:
    """How a refusal names the call with no result that `expr`, of the inferred
    type `t`, evaluates to, or None when `expr` has a value (or an unknown one).
    A position whose declared type `expected` asks for a `Unit` takes the call.

    The branches of a conditional, the arms of a `match`, the payload of a
    constructor, the elements of a list literal and the fields of a record
    literal are looked through: each hands the call's missing value on."""
    from .parser import (ExprBlockArm, ExprCall, ExprField, ExprIf, ExprMatch,
                         ExprVar)
    if _mentions_unit(expected):
        return None

    def inner(sub, env, want=None):
        # only a call is read off its type: an unknown branch hides under the
        # type of its sibling
        known = infer_ast(sub, env, types) if isinstance(sub, ExprCall) else None
        return no_result_call(sub, known, env, types, want)

    parts = _parts(expr, expected, tenv, types)
    if parts is not None:
        return next(filter(None, (inner(e, tenv, want) for e, want, _ in parts)), None)
    if isinstance(expr, ExprCall):
        if t is not None and not _mentions_unit(t):
            return None
        if isinstance(expr.callee, ExprField):
            return None
        name = expr.callee.name if isinstance(expr.callee, ExprVar) else None
        if t is not None and name not in tenv:
            sig = (types.get(FNS_KEY) or {}).get(name)
            for arg in _handed_on(sig, expr.args):
                call = inner(arg, tenv)
                if call:
                    return call
        if t == "Unit":
            return f"`{name}(...)`" if name is not None else "this call"
        return None
    if isinstance(expr, ExprIf):
        return inner(expr.then, tenv) or inner(expr.otherwise, tenv)
    if isinstance(expr, ExprBlockArm):
        env = dict(tenv)
        for stmt in expr.stmts:
            _extend_arm_tenv(stmt, env, types, None)
        return inner(expr.tail, env)
    if isinstance(expr, ExprMatch):
        for _pattern, bind, body in expr.arms:
            env = dict(tenv)
            if bind is not None:
                bind_local(env, bind, None)
            call = inner(body, env)
            if call:
                return call
    return None


def _states_no_result(expr, t: str | None, tenv: dict, types: dict) -> bool:
    """Whether `expr` is a call with no result to a `fn` that declares none, as
    against one written `-> Unit`."""
    call = no_result_call(expr, t, tenv, types) or ""
    sig = (types.get(FNS_KEY) or {}).get(call[1:].partition("(")[0]) or {}
    return bool(sig.get("no_result"))


def refuse_no_result(expr, t: str | None, tenv: dict, types: dict,
                     filename: str | None, where: str,
                     expected: str | None = None) -> None:
    """Refuse `expr` in a position that needs a value when it is a call that
    returns none. A position whose declared type asks for a `Unit` takes it;
    when only some branches of `expr` are such calls, each branch is held to
    that type."""
    if not filename:
        return
    if _mentions_unit(expected) and no_result_call(expr, t, tenv, types):
        if type(expr).__name__ in ("ExprIf", "ExprMatch"):
            return check_ast(expr, expected, tenv, types, filename, where)
        for part, want, place in _parts(expr, expected, tenv, types) or ():
            if want:
                refuse_no_result(part, infer_ast(part, tenv, types), tenv, types,
                                 filename, place, want)
    call = no_result_call(expr, t, tenv, types, expected)
    if call:
        raise no_result_error(filename, getattr(expr, "line", 0), where, call)


def no_result_node(node, t: str | None, tenv: dict, types: dict,
                   services: dict, expected: str | None = None) -> str | None:
    """The lowered-IR twin of `no_result_call`."""
    if not isinstance(node, dict) or _mentions_unit(expected):
        return None

    def inner(sub, env, want=None):
        known = infer_ir(sub, env, types, services) \
            if isinstance(sub, dict) and sub.get("kind") in ("fn", "call") else None
        return no_result_node(sub, known, env, types, services, want)

    kind = node.get("kind")
    parts = _parts(node, expected, tenv, types)
    if parts is not None:
        return next(filter(None, (inner(e, tenv, want) for e, want, _ in parts)), None)
    if kind in ("fn", "call"):
        if t is not None and not _mentions_unit(t):
            return None
        callee = node.get("callee") if isinstance(node.get("callee"), dict) else {}
        name = node.get("name") if kind == "fn" else (
            surface_name(callee["id"]) if callee.get("kind") == "name" else None)
        if t is not None and kind == "fn":
            sig = (types.get(FNS_KEY) or {}).get(name)
            for arg in _handed_on(sig, node.get("args") or []):
                call = inner(arg, tenv)
                if call:
                    return call
        # a service method is not a `fn`: `let _ = emit s.op(x)` stays admitted
        return f"`{name}(...)`" if t == "Unit" and name is not None else None
    if kind == "if":
        return inner(node.get("then"), tenv) or inner(node.get("else"), tenv)
    if kind == "do":
        env = dict(tenv)
        for st in node.get("stmts") or []:
            bind_local(env, st.get("name"),
                       infer_ir(st.get("value"), env, types, services))
        return inner(node.get("tail"), env)
    if kind == "match":
        for arm in node.get("arms") or []:
            env = dict(tenv)
            if arm.get("bind") is not None:
                bind_local(env, arm["bind"], arm.get("payload_type"))
            call = inner(arm.get("body"), env)
            if call:
                return call
    return None


def refuse_no_result_node(node, t: str | None, tenv: dict, types: dict,
                          services: dict, filename: str | None, line: int,
                          where: str, expected: str | None = None) -> None:
    """The lowered-IR twin of `refuse_no_result`."""
    if not filename:
        return
    if _mentions_unit(expected) and no_result_node(node, t, tenv, types, services):
        if node.get("kind") in ("if", "match"):
            return check_ir(node, expected, tenv, types, services, filename, line, where)
        for part, want, place in _parts(node, expected, tenv, types) or ():
            if want:
                refuse_no_result_node(part, infer_ir(part, tenv, types, services), tenv,
                                      types, services, filename, line, place, want)
    call = no_result_node(node, t, tenv, types, services, expected)
    if call:
        raise no_result_error(filename, line, where, call)


# ------------------------------------------------------- AST inference

def _mixed_numeric(a: str | None, b: str | None) -> bool:
    """`Int32` beside another numeric type: the pair arithmetic refuses to mix
    (docs/arithmetic.md, "Sized integers")."""
    return a in _NUMERIC and b in _NUMERIC and a != b and "Int32" in (a, b)


_WIDTH_HINT = ("convert explicitly — `.to_int()` widens an Int32 to Int, "
               "`.to_int32()` narrows an Int to Int32 (docs/arithmetic.md)")


def _refuse_mixed_order(op: str, lt: str | None, rt: str | None,
                        filename: str | None, line: int) -> None:
    """An order needs two values of one kind (issue #4161). A `Str` has none
    with a number, and `Int32` beside `Int` or `Float` is the pair arithmetic
    refuses; `Int` against `Float` widens in both."""
    if not filename or not lt or not rt:
        return
    if (lt == "Str") != (rt == "Str"):
        raise RevlError(
            filename, line,
            f"`{op}` cannot order `{render_type(lt)}` against "
            f"`{render_type(rt)}`",
            hint="both operands must be numbers or both `Str`: parse a `Str` "
                 "with `.to_int()`, or render a number with `.to_str()`",
            code="T1", category="type-mismatch", expected=lt, actual=rt)
    if _mixed_numeric(lt, rt):
        raise RevlError(
            filename, line,
            f"`{op}` does not mix `{render_type(lt)}` and `{render_type(rt)}`",
            hint=_WIDTH_HINT, code="T1", category="type-mismatch",
            expected=lt, actual=rt)


def _refuse_needle_width(method: str, elem: str | None, needle: str | None,
                         filename: str | None, line: int) -> None:
    """A search compares its needle with each element, so a number of another
    width is not widened into the element type (issue #4161)."""
    if filename and _mixed_numeric(elem, needle):
        raise mismatch(filename, line, f"builtin `{method}` argument", elem,
                       needle, extra_hint=_WIDTH_HINT)


def _refuse_mixed_items(items: list, filename: str, line: int) -> None:
    """`items`: the inferred element types of one list literal."""
    first = next((t for t in items if t in _NUMERIC), None)
    for t in items:
        if _mixed_numeric(first, t):
            raise RevlError(
                filename, line,
                f"a list literal does not mix `{render_type(first)}` and "
                f"`{render_type(t)}`",
                hint=_WIDTH_HINT, code="T1", category="type-mismatch",
                expected=first, actual=t)


def refuse_mixed_list(expr, tenv: dict, types: dict, filename: str | None) -> None:
    """Refuse a list literal of `Int32` beside another numeric type where no
    type is declared for it (issue #4161): a `let` without an annotation, the
    receiver of a method, an indexed or an iterated literal. Its element type
    would follow from the order written. Where a type is declared (an
    argument, a return, an annotated `let`) each element widens to it."""
    from .parser import ExprIf, ExprList
    if not filename:
        return
    if isinstance(expr, ExprList):
        for item in expr.items:
            refuse_mixed_list(item, tenv, types, filename)
        _refuse_mixed_items([infer_ast(e, tenv, types) for e in expr.items],
                            filename, expr.line)
    elif isinstance(expr, ExprIf):
        refuse_mixed_list(expr.then, tenv, types, filename)
        refuse_mixed_list(expr.otherwise, tenv, types, filename)


def refuse_mixed_list_node(node, tenv: dict, types: dict, services: dict,
                           filename: str | None, line: int) -> None:
    """The lowered-IR twin of `refuse_mixed_list`."""
    if not filename or not isinstance(node, dict):
        return
    if node.get("kind") == "list":
        items = node.get("items") or []
        for item in items:
            refuse_mixed_list_node(item, tenv, types, services, filename, line)
        _refuse_mixed_items([infer_ir(e, tenv, types, services) for e in items],
                            filename, line)
    elif node.get("kind") == "if":
        for branch in ("then", "else"):
            refuse_mixed_list_node(node.get(branch), tenv, types, services,
                                   filename, line)


def _refuse_no_member(name: str, target: str | None, filename: str,
                      line: int) -> None:
    """A field read on a `Result`, or on a call with no result: neither has
    fields (issue #4161)."""
    head = parse_type(target)[0]
    if head not in ("Result", "Unit"):
        return
    message = f"field access `.{name}` expects a record, got `{render_type(target)}`"
    hint = NO_RESULT_HINT
    if head == "Result":
        message += ": a `Result` has no fields"
        hint = ("`match` on it to read the `Ok` or the `Err` payload, or bind "
                "the `Ok` payload with `try` (syntax-2.0 §2)")
    raise RevlError(filename, line, message, hint=hint, code="T1",
                    category="type-mismatch", expected="a record",
                    actual=render_type(target))


def _binop_type(op: str, lt: str | None, rt: str | None,
                filename: str | None, line: int, types: dict | None = None):
    if op == "++":
        # `a ++ b` parses (parser._bin) only so that BOTH operand types are in
        # hand here: `++` is not a revl operator, but it concatenates strings in
        # JS/PHP/Lua/Perl/SQL, so an author whose task is building a `Str`
        # guesses it first. With two `Str`s the refusal names `+` and
        # `.concat(b)`; every other shape keeps the increment wording
        # (issue #2150). Raised even without a filename — `++` has no type to
        # return, so there is no gradual reading of it — and from here because
        # this one function types every binary node on both strata
        # (`infer_ast` and the IR-level `infer_ir`).
        raise foreign_increment_refusal(filename, line, op, lt, rt)
    if is_poison(lt) or is_poison(rt):
        # item 386 Stage 2 / issue #3969: an operand bound by a statement that
        # already refused reads as the absorbing sentinel; the operation is
        # poison too and says nothing, so one mistake is one error.
        return POISON
    if op in ("==", "!=", "===", "!=="):
        # `types` is the declared-type table: without it a record LITERAL
        # compared with a value of a declared record type (`p == { x: 1, y: 2 }`)
        # meets an unresolvable nominal and fails closed now that `compatible`
        # decides structural-vs-nominal instead of waving it through.
        if filename and lt and rt and not (compatible(lt, rt, types)
                                           or compatible(rt, lt, types)):
            raise incomparable(filename, line, op, lt, rt)
        if filename and lt and rt:
            inner = nested_widening(lt, rt, types)
            if inner:
                raise nested_widening_error(filename, line, op, lt, rt, inner)
            if lt == rt == "Unit":
                raise mismatch(filename, line, f"operand of `{op}`", "a value", lt)
        return "Bool"
    if op in ("<", "<=", ">", ">="):
        for t in (lt, rt):
            if filename and t == "Unit":
                raise mismatch(filename, line, f"operand of `{op}`",
                               "Int, Float, Int32 or Str", t)
            if filename and t and parse_type(t)[0] not in _NUMERIC | {"Str"}:
                raise RevlError(filename, line, f"`{op}` cannot order `{render_type(t)}` values")
        _refuse_mixed_order(op, lt, rt, filename, line)
        return "Bool"
    if op in ("&&", "||"):
        for t in (lt, rt):
            if filename and t and t != "Bool":
                raise mismatch(filename, line, f"operand of `{op}`", "Bool", t)
        return "Bool"
    if op == "??":
        lhead, largs = parse_type(lt)
        if lhead == "Opt":
            inner = largs[0] if largs else None
            return join(inner, rt) or inner or rt
        if filename and lt and not _is_wildcard(lt):
            # `??` supplies a fallback for an absent optional; on a value that
            # is always present it is meaningless, and the tiers that model
            # Opt as Option/Optional cannot even render it
            raise RevlError(
                filename, line,
                f"`??` needs an optional on the left, got `{render_type(lt)}`",
                hint="`a ?? b` supplies a fallback when `a` is absent — a "
                     "non-optional is always present, so the fallback is dead "
                     "(syntax-2.0 §2)",
                code="T1", category="type-mismatch",
            )
        return lt or rt
    if op in ("&", "|", "^", "<<", ">>"):
        # Bitwise operators are Int32-only (item 366, docs/arithmetic.md).
        # Int (64-bit) is deliberately excluded: `<<` grows without bound on
        # the arbitrary-precision hosts (python `int`, ts `BigInt`), so a
        # uniform 64-bit two's-complement shift would need a re-imposed wrap on
        # exactly those tiers — a per-tier divergence, the kind the sized-int
        # design avoids. Int32 has a fixed hardware width everywhere, so the
        # lowering is uniform. Bitwise ops do NOT trap (bit patterns, not
        # arithmetic); `>>` is the arithmetic (sign-extending) shift and the
        # shift count is taken mod 32. For a shift, both operands are Int32
        # (the count too) and the result is Int32.
        for t in (lt, rt):
            if filename and t and parse_type(t)[0] != "Int32":
                is_int = parse_type(t)[0] == "Int"
                raise RevlError(
                    filename, line,
                    f"`{op}` requires `Int32` operands, got `{render_type(t)}`",
                    hint=("bitwise operators are Int32-only — narrow with "
                          "`.to_int32()` (docs/arithmetic.md)") if is_int else
                         "bitwise operators are Int32-only (docs/arithmetic.md)",
                    code="T1", category="type-mismatch")
        return "Int32"
    if op == "+":
        if lt == "Str" or rt == "Str":
            # String `+` is concatenation of two `Str`s. A KNOWN non-`Str`
            # operand is refused — numeric included. A mixed `Str + Int`
            # scattered across the tiers (issue #549): python raised a
            # `TypeError`, go REFUSED to compile, while rust/ts/java coerced the
            # int and rendered `"n=3"`. Rather than leave that to diverge at
            # runtime, the frontend refuses the mix here, so it is a compile
            # error on EVERY tier (docs/stdlib-2.0.md: `+` on `Str` concatenates
            # strings; convert with `.to_str()` first). An UNKNOWN operand stays
            # on the gradual frontier (result `None`), unchanged.
            if filename and ((lt and lt != "Str") or (rt and rt != "Str")):
                bad = lt if lt != "Str" else rt
                raise mismatch(filename, line, "operand of string `+`", "Str", bad)
            return "Str" if (lt == "Str" and rt == "Str") else None
        # fall through to numeric
    if op in ("+", "-", "*", "/", "%"):
        for t, side in ((lt, "left"), (rt, "right")):
            if filename and t and t not in _NUMERIC:
                # issue #3491: `+` is not arithmetic-only — `Str + Str`
                # concatenates (the branch above) — and a List operand has a
                # working form the refusal should name.
                if op == "+" and parse_type(t)[0] == "List":
                    raise RevlError(
                        filename, line,
                        f"`+` does not join lists (got `{render_type(t)}` as the "
                        f"{side} operand)",
                        hint="join two lists with `xs.concat(ys)`; add one element "
                             "with `xs = xs.push(x)`",
                        code="T1", category="type-mismatch",
                        expected="Int, Float, Int32 or Str", actual=render_type(t),
                    )
                want = ("Int, Float, Int32 or Str" if op == "+" else "Int")
                raise mismatch(filename, line, f"operand of `{op}`", want, t)
        if op == "/":
            # `/` is TRUE division and yields Float even on two Ints, because
            # §0 governs: `/` is spelled exactly as TypeScript spells it, and
            # in TypeScript `7 / 2` is 3.5. Typing it `Int` was the reason
            # python and TypeScript "disagreed" with rust — they were being
            # faithful to the syntax and the checker was not.
            # Integer division has its own spellings (docs/arithmetic.md):
            # `div_trunc`, `div_floor`, `div_euclid`.
            if lt in _NUMERIC and rt in _NUMERIC:
                return "Float"
            return None
        # `+ - * %` do not silently mix widths. Int32 widens to Int only at
        # value-flow positions (let/return/argument), never inside arithmetic:
        # a mixed-width binop is a request to make the conversion visible, not a
        # place to hide one. `.to_int()` widens, `.to_int32()` narrows
        # (docs/arithmetic.md). `/` is exempt above — it always yields Float, so
        # both sides widen to Float regardless and nothing is lost.
        if "Int32" in (lt, rt) and lt != rt and lt is not None and rt is not None:
            if filename:
                raise RevlError(
                    filename, line,
                    f"`{op}` does not mix `{render_type(lt)}` and "
                    f"`{render_type(rt)}`",
                    hint="convert explicitly — `.to_int()` widens an Int32 to "
                         "Int, `.to_int32()` narrows an Int to Int32 "
                         "(docs/arithmetic.md)",
                    code="T1", category="type-mismatch")
            return None
        if op == "%" and (lt == "Int32" or rt == "Int32"):
            # `%` (and the named `div_*`/`mod`) stay Int-only in this pass: the
            # remainder is width-agnostic in value but its zero-divisor *fault*
            # is not uniform once Int32 is a `number` on ts / an i32 on wasm.
            # Widen with `.to_int()` to take a remainder (docs/arithmetic.md).
            if filename:
                raise RevlError(
                    filename, line,
                    "`%` is Int-only; widen the Int32 operands with `.to_int()` "
                    "first (docs/arithmetic.md)",
                    code="T1", category="type-mismatch")
            return None
        if lt == "Float" or rt == "Float":
            return "Float"
        if lt == "Int32" and rt == "Int32":
            return "Int32"
        if lt == "Int" and rt == "Int":
            return "Int"
        return None
    return None


_BUILTIN_SIG = {
    # method: (receiver family, [arg types or "@elem"], return or "@self"/"@elem")
    "length": ("sized", [], "Int"),
    "push": ("List", ["@elem"], "@self"),
    "slice": ("sized", ["Int", "Int"], "@self"),
    "charAt": ("Str", ["Int"], "Str"),
    "charCodeAt": ("Str", ["Int"], "Int"),
    # Codepoint-at-index scan (roadmap item 276, docs/stdlib-2.0.md
    # §Str.codepoint_at): the Unicode scalar at code-point index i, returned
    # directly so the self-host lexer's per-byte hot path stops spelling it as
    # `code0(source.charAt(j))` (a 1-char Str alloc + a revl-fn round-trip).
    # Str receiver, one Int index, Int result — the family of charCodeAt.
    "codepoint_at": ("Str", ["Int"], "Int"),
    "concat": ("sized", ["@self"], "@self"),
    # The second parameter is the optional start index `from` (issue #3512),
    # a code-point (Str) or element (List) index clamped into [0, length]; the
    # sweep below `zip`s, so a one-argument call checks only the needle.
    "indexOf": ("sized", ["@member", "Int"], "Int"),
    "split": ("Str", ["Str"], "List[Str]"),
    "join": ("List", ["Str"], "Str"),
    "repeat": ("Str", ["Int"], "Str"),
    # The prefix/suffix probes (FR-6, docs/stdlib-2.0.md §Str.startsWith):
    # protocol parsing is prefix-tagged (`FINAL `, `TOOL_CALL `), and the
    # harness hit a real off-by-one (`"TOOL_CALL "` is 10 chars, sliced 9)
    # that `slice`-then-compare cannot catch. Str-only, matching the family
    # of the other Str-builtins.
    "startsWith": ("Str", ["Str"], "Bool"),
    "endsWith": ("Str", ["Str"], "Bool"),
    # Single-character ASCII classification (roadmap item 233, docs/stdlib-2.0.md
    # §Str.is_alnum). Str-only, no argument, Bool result — the family of the
    # other Str builtins. Recognized so the self-host lexer's per-byte hot path
    # (`is_alnum(source.charAt(j))` etc.) lowers to a native inline test on the
    # py tier instead of a revl-fn call. ASCII, single code point: is_digit is
    # `0`-`9`; is_alpha is `a`-`z`/`A`-`Z` (letters only — NOT `_`); is_alnum is
    # their union; is_space is space/tab/LF/CR. The receiver is a one-char Str
    # (an empty receiver is false and no input faults; multi-character input is
    # outside the per-character contract — the lexer only ever hands one char).
    "is_alnum": ("Str", [], "Bool"),
    "is_digit": ("Str", [], "Bool"),
    "is_alpha": ("Str", [], "Bool"),
    "is_space": ("Str", [], "Bool"),
    # Strip whitespace from both ends (issue #3361, docs/stdlib-2.0.md
    # §Str.trim). The set is exactly `is_space`'s (space, tab, LF, CR), so a
    # trimmed text is the same on every tier rather than each host's own
    # notion of whitespace (JS `trim()` and python `strip()` disagree, #3265).
    "trim": ("Str", [], "Str"),
    # The UTF-8 pair between text and bytes (issue #3540, docs/stdlib-2.0.md
    # §Bytes.text). `b.text()` decodes, each ill-formed sequence becoming one
    # U+FFFD (the WHATWG decoder's rule, which python's "replace" handler
    # follows), so a request body that is not UTF-8 still reads as text;
    # `s.bytes()` encodes, a lone surrogate becoming U+FFFD's three bytes.
    "text": ("Bytes", [], "Str"),
    "bytes": ("Str", [], "Bytes"),
    # Integer division and modulo, named rather than defaulted (§0 keeps `/`
    # and `%` meaning what TypeScript means by them; these say what they do).
    # docs/arithmetic.md gives the definitions and the divergence they close.
    "div_trunc": ("Int", ["Int"], "Int"),
    "div_floor": ("Int", ["Int"], "Int"),
    "div_euclid": ("Int", ["Int"], "Int"),
    # `mod` is the named integer remainder that rides the same Int-family
    # dispatch as its `div_*` siblings (lower._BUILTIN_METHODS and _DIVIDES_BY
    # both list it). It was missing here, so `builtin_check` returned `None`
    # for its result and `let s: Str = 7.mod(3)` type-checked silently
    # (issue #549). The row pins the result to Int so a mismatched binding is
    # the compile error it should always have been.
    "mod": ("Int", ["Int"], "Int"),
    # Width conversions between Int and Int32 (docs/arithmetic.md, "Sized
    # integers"). `.to_int()` is the explicit spelling of the lossless Int32 ->
    # Int widening (which is also implicit at value-flow positions).
    # `.to_int32()` narrows Int -> Int32; it can lose bits, so it is ALWAYS
    # explicit and re-imposes the 32-bit bound at runtime, trapping
    # `revl: Int32 overflow` exactly as Int traps at the i64 edge.
    # `to_int` is also the `Str -> Opt[Int]` parsing builtin (FR-9): the first
    # method whose spelling is shared by two receiver families, so its entry
    # is a dict keyed by family rather than a single sig — `builtin_check`
    # picks the row by the receiver head and refuses a receiver that matches
    # neither.
    "to_int": {
        "Int32": ("Int32", [], "Int"),
        "Str": ("Str", [], "Opt[Int]"),
    },
    "to_int32": ("Int", [], "Int32"),
    # The reverse of `codepoint_at` (issue #2285, docs/stdlib-2.0.md
    # §Int.to_char): the one-code-point Str for a Unicode scalar value, and ""
    # for anything else (negative, a surrogate, above U+10FFFF). It is the
    # blessed per-tier primitive behind `stdlib/str.rvl`'s `str_char`: the
    # source reader folds a CR byte to LF and `"..."` carries no escapes, so a
    # carriage return or a NUL has no other spelling in pure revl.
    "to_char": ("Int", [], "Str"),
    # The total, value-returning forms (docs/arithmetic.md, "The total
    # arithmetic forms"): same value as their faulting counterparts where
    # that value fits, `Err(reason)` instead of the fault otherwise — `fail`
    # cannot serve here (it is a component construct, refused in a pure fn),
    # so the error travels as a value. The Err payload is `Str` because it is
    # the one type every tier can hold in a Result without new
    # representation.
    "checked_add": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_sub": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_mul": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_div_trunc": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_div_floor": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_div_euclid": ("Int", ["Int"], "Result[Int, Str]"),
    "checked_mod": ("Int", ["Int"], "Result[Int, Str]"),
    # The Map value type (docs/stdlib-2.0.md §Map): persistent, Str-keyed.
    # Method names are deliberately disjoint from the host verb set
    # (`open/close/query/execute/new/get/insert/remove/drop`) so the two
    # namespaces stay collision-free by construction; dispatch is also by
    # receiver kind, since a host-family receiver routes to
    # _HOST_FAMILIES before this table is ever consulted. `@elem` below
    # means the map's VALUE parameter (targs[1]), not its key.
    "set": ("Map", ["Str", "@elem"], "@self"),
    "lookup": ("Map", ["Str"], "Opt[@elem]"),
    "has": ("Map", ["Str"], "Bool"),
    # The iteration/remove step (docs/stdlib-2.0.md §Map): size and keys are
    # methods like their siblings (no free-function namespace); keys() yields
    # ascending canonical Str order — a pure function of the key set, pinned
    # per tier by tests. remove() is persistent (new map) and TOTAL: an
    # absent key is a no-op returning an equal map, never an error.
    "size": ("Map", [], "Int"),
    # `keys` is spelled for two receiver families: the Map key set (above) AND
    # the Value record-key enumeration (roadmap item 189 — the dot-method form
    # of stdlib/value.rvl's `value_keys`). Select the row by the receiver head,
    # exactly as `to_int` does (Int32-widen vs Str-parse). The Value row is one
    # of the four Value dot-accessors (`.field`/`.str`/`.list`/`.keys`); each
    # lowers to a plain call of its `value_*` free function, so the dot form is
    # PURE SUGAR that emits byte-identically to the nested free-function form.
    "keys": {
        "Map": ("Map", [], "List[Str]"),
        "Value": ("Value", [], "List[Str]"),
    },
    # ------------------------------------------------------------- Value access
    # The Value dot-method accessors (roadmap item 189, DECIDED option A):
    # receiver-first sugar for stdlib/value.rvl's `value_*` free functions, so
    # `node.field("callee").field("name").str()` reads left-to-right instead of
    # the inside-out `value_str(value_field(value_field(node, "callee"),
    # "name"))`. Registered here (and in lower._BUILTIN_METHODS) as builtin
    # methods like `.charAt()` — NO new IR expr-kind. Each lowers to a plain
    # CALL of its `value_*` equivalent (value_field/value_str/value_list, and
    # `keys` above), so the emitted code is byte-identical to the free-function
    # spelling on every tier value.rvl runs on. `.keys()` shares its name with
    # `Map.keys()` above, hence the multi-receiver dict row. Total accessors:
    # a shape mismatch reads back a typed default (never a fault), inherited
    # verbatim from the free-function bodies (docs/stdlib-value.md).
    "field": ("Value", ["Str"], "Value"),
    "str": ("Value", [], "Str"),
    "list": ("Value", [], "List[Value]"),
    "remove": ("Map", ["Str"], "@self"),
    # The rendering builtin (docs/stdlib-2.0.md §Int.to_str): decimal
    # spelling, total over the whole i64 range including Int.MIN. A method
    # on the Int family — the same dispatch div_trunc rides — because revl
    # has no free-function namespace to pollute. Spelled for two receiver
    # families (like `to_int`): the Int decimal AND the Float rendering
    # (review item 12, the "Float is one-way" wall — a Float could enter
    # arithmetic but never render back). The Float row emits the SAME
    # canonical ECMAScript `Number::toString` every tier already produces for
    # a `${aFloat}` interpolation (docs/strings.md), so the two spellings
    # agree byte-for-byte; the receiver head selects the row, exactly as it
    # does for `to_int`.
    "to_str": {
        "Int": ("Int", [], "Str"),
        "Float": ("Float", [], "Str"),
    },
}

#: Builtins whose last `_BUILTIN_SIG` parameter may be left out, mapped to the
#: receiver heads that accept it and the value an omitted one stands for. Any
#: other receiver takes the method without it.
_BUILTIN_OPTIONAL_LAST = {"indexOf": (("Str", "List"), "0")}


# Host builtins (DESIGN §7). Each backend already carried its own copy of
# these signatures — rust in a table, java in its stubs, wasm as an i32
# assumption, python/TS not at all — so four tiers disagreed about a contract
# no one enforced. `await Job.run(1)` type-checked and then failed in `rustc`
# and `javac`. The frontend owns it now; the tiers implement it.
#
# Arguments only. A host builtin's *result* is a host-valued object, which
# typecheck.py's header already enumerates as part of the unchecked frontier
# (and which `revl audit` surfaces via G8) — so nothing here claims to know
# what comes back.
_HOST_ARG_SIG: dict[str, list[str]] = {
    "Map.new": [],
    "Map.drop": [],
    "Map.insert": ["Str", "Str"],
    "Map.insert_if_absent": ["Str", "Str"],
    "Map.remove": ["Str"],
    "Map.get": ["Str"],
    "Pool.open": ["Str", "Int"],
    "Pool.close": [],
    "Pool.query": ["Str"],
    "Pool.execute": ["Str"],
    "Job.run": ["Str"],
    # item 130 (docs/design/130-stream-reactive-types.md). Exactly the Slice 1
    # revl SURFACE, no more: `Stream.source()` opens the reference-tier provider,
    # and `close` is the terminal-delivering inverse the subscription's core
    # guarantee rests on; `Subscription` is the host-local family a `subscribe`
    # binds — `next` awaits an item raced against a cancel token, `close` is the
    # synchronous bracket inverse. Results stay opaque.
    #
    # The provider-DRIVING verbs (`emit`/`fault`) are deliberately absent. A
    # Slice 1 test provider is driven from the harness, never from revl source
    # (design §8: "a test provider `emit`s items explicitly"), and `emit` is a
    # revl keyword that cannot parse as a method call at all. Listing them would
    # grow the shared host-verb namespace — the disjointness invariant pinned in
    # tests/test_map_value_type.py — for a surface no admitted program can reach.
    # item 130 Slice 3 adds NO verb here: `merge(a, b)` is parsed in the
    # `subscribe` head (parser.subscribe_form), the one position the surface
    # already controls, exactly as Slice 2 parses `map`/`filter`/`take` as
    # stages. A `<src>.merge(..)` method spelling would grow this shared
    # namespace for a combinator, which is what the disjointness invariant
    # forbids — so the exact-set pin in tests/test_map_value_type.py is
    # untouched by this slice.
    "Stream.source": [],
    "Stream.close": [],
    "Subscription.next": [],
    "Subscription.close": [],
}


# Host builtin *results* (item 397). The frontier deliberately types arguments
# and not results — a host stub returns a host-valued object the frontend does
# not model (see the _HOST_ARG_SIG header). `insert_if_absent` is the first
# host verb whose result the program MUST consume in checked code: the atomic
# CAS returns a `Bool` the caller branches on with a pure `if`. So the frontier
# gains a result column for exactly the verbs that declare one; every other
# host verb's result stays opaque (`builtin_check` returns None below). This is
# a deliberate one-verb breach of the opaque-result frontier, not a policy
# change (docs/design/397-insert-if-absent.md §The result type).
_HOST_RESULT_SIG: dict[str, str] = {
    "Map.insert_if_absent": "Bool",
}


# Host ACQUIRE verbs: the constructor of a host family whose release is a
# SEPARATE verb, mapped to that release. Calling one opens a host resource that
# nothing reclaims until its inverse runs, so the call belongs in an acquisition
# bracket (`effect <acquire> undo <release>`) and nowhere else — the bracket is
# what registers the release with the activation's teardown accumulator.
#
# Derived by hand rather than from `_HOST_ARG_SIG` because the pairing is a
# semantic claim, not a naming one: `Job.run` is deliberately absent (a job is
# fire-and-forget; the family declares no release verb), and `Map.empty` is a
# VALUE constructor, not a host acquisition, intercepted long before any host
# path.
_HOST_ACQUIRE_VERBS: dict[str, str] = {
    "Map.new": "drop",
    "Pool.open": "close",
    "Stream.source": "close",
}


def host_check(fn: str, arg_types: list, filename: str | None, line: int) -> None:
    """Check a host builtin call against its declared argument types."""
    params = _HOST_ARG_SIG.get(fn)
    if params is None or not filename:
        return
    if len(arg_types) != len(params):
        raise RevlError(
            filename, line,
            f"host builtin `{fn}` takes {len(params)} argument"
            f"{'' if len(params) == 1 else 's'}, got {len(arg_types)}",
            hint=f"the signature is `{fn}({', '.join(params) or ''})`",
            code="HOST-ARITY", category="host-boundary")
    for expected, actual in zip(params, arg_types):
        if actual and not compatible(expected, actual):
            raise mismatch(filename, line, f"host builtin `{fn}` argument",
                           expected, actual)


# Host-object *families*, derived from _HOST_ARG_SIG's dotted names. The
# constructor form (`Map.new()`, `Pool.open(..)`) infers the family as its
# static type, and a method call on a family-typed receiver is checked here:
# an unknown method is a compile error (the typo'd `m.putt(k)` used to emit
# `_revl_field(m, 'putt')(..)` — a guaranteed AttributeError at host runtime,
# invisible to every tier's compiler), and arguments are checked exactly like
# the call form. What stays deliberately opaque is the *result*: no entry
# claims to know what a stub returns, so values flowing OUT of host objects —
# and receivers whose provenance no constructor pins (an extern's return) —
# remain on the G8 audit surface, not the checked one (docs/contract-errata.md).
_HOST_FAMILIES: dict[str, dict[str, list[str]]] = {}
for _dotted, _params in _HOST_ARG_SIG.items():
    _family, _, _method = _dotted.partition(".")
    _HOST_FAMILIES.setdefault(_family, {})[_method] = _params


# The stdlib method table (`_BUILTIN_SIG` here, `_BUILTIN_METHODS` in
# lower.py) and the host-verb surface (`_HOST_FAMILIES` above) must stay
# disjoint except for the ONE documented overlap (`remove`,
# docs/stdlib-2.0.md §Map). This is checked HERE, at table-edit time — the
# moment either module is imported — not at golden-diff time: the mapiter run
# proved that editing one table silently reclassifies every call site on the
# other side (adding `remove` turned every host stub's `store.remove(k)` into
# a stdlib builtin and broke 16 tests) with the disjointness invariant living
# only in a test assertion (dogfood/findings-mapiter.md §2). Dispatch is by
# receiver kind, so any overlap beyond the sanctioned one is a landmine the
# tests only find later.
_HOST_VERB_NAMES = frozenset(
    _method for _methods in _HOST_FAMILIES.values() for _method in _methods)
_SANCTIONED_OVERLAP = frozenset({"remove"})


def _check_method_namespace_disjoint(builtin_names, table: str) -> None:
    """Fail at table-edit time if a stdlib method name collides with a host
    verb beyond the documented `remove` overlap."""
    extra = set(builtin_names) & _HOST_VERB_NAMES - _SANCTIONED_OVERLAP
    if extra:
        raise RuntimeError(
            "stdlib/host method-name collision in " + table + ": "
            + ", ".join(sorted(f"`{n}`" for n in extra))
            + " appear in both the stdlib method table and the host stub "
            "surface; only `remove` is a documented overlap "
            "(docs/stdlib-2.0.md §Map) — rename one side at the table, "
            "not in a test"
        )


_check_method_namespace_disjoint(_BUILTIN_SIG, "_BUILTIN_SIG")


def host_family_check(family: str, method: str, arg_types: list,
                      filename: str | None, line: int) -> None:
    """Check a method call on a family-typed host receiver."""
    methods = _HOST_FAMILIES[family]
    params = methods.get(method)
    if params is None:
        if filename:
            raise RevlError(
                filename, line,
                f"`{family}` has no method `{method}` "
                f"(its surface: {', '.join(sorted(methods))})",
                hint="host objects are checked against the stub surface spelled "
                     "in docs/stdlib-2.0.md — a misspelled method compiles on "
                     "every tier and only fails at the host runtime",
                code="HOST-METHOD", category="host-boundary")
        return
    if filename and len(arg_types) != len(params):
        raise RevlError(
            filename, line,
            f"host `{family}.{method}` takes {len(params)} argument"
            f"{'' if len(params) == 1 else 's'}, got {len(arg_types)}",
            hint=f"the signature is `.{method}({', '.join(params) or ''})`",
            code="HOST-ARITY", category="host-boundary")
    for expected, actual in zip(params, arg_types):
        if filename and expected and actual and not compatible(expected, actual):
            raise mismatch(filename, line,
                           f"host `{family}.{method}` argument", expected, actual)


def builtin_check(method: str, target_type: str | None, arg_types: list,
                  filename: str | None, line: int,
                  types: dict | None = None,
                  receiver_name: str | None = None) -> str | None:
    """Type a stdlib method call; raises on definite mismatches.

    `types` is the declared-type table, passed through to `compatible` so a
    structural record literal argument still meets the nominal element type of
    the receiver (`xs: List[Row]` then `xs.push({ id: 1 })`). Without it that
    comparison fails closed, which is right for an unresolvable head and wrong
    for a resolvable one."""
    # item 386, Stage 2: a poisoned receiver (a binding whose initializer was a
    # recovered type error) is folded to the unknown receiver here, so the
    # receiver-family refusals below stay silent — `compatible` already treats
    # POISON as a wildcard, but the family checks compare type heads directly,
    # and re-reporting a mismatch at every later use of the poisoned binding is
    # exactly the cascade the sentinel exists to prevent. The diagnostic was
    # already emitted where the poison was born.
    if is_poison(target_type):
        target_type = None
    # a method call on a constructor-tracked host receiver (`store.get(k)`
    # where `store = Map.new()`): checked against the family surface, result
    # opaque (see _HOST_FAMILIES)
    if target_type in _HOST_FAMILIES:
        host_family_check(target_type, method, arg_types, filename, line)
        # A result-declared host verb (item 397: `insert_if_absent -> Bool`)
        # returns its declared type instead of the opaque `None`; every other
        # host verb's result stays on the G8 audit surface.
        return _HOST_RESULT_SIG.get(f"{target_type}.{method}")
    sig = _BUILTIN_SIG.get(method)
    if sig is None:
        return None
    if isinstance(sig, dict):
        # A method spelled for several receiver families (`to_int`: the Int32
        # widening AND the Str parse — docs/arithmetic.md and docs/stdlib-2.0.md
        # §Str.to_int). Select the row by the receiver head; a receiver that
        # matches no row is refused, listing the admitted families — the same
        # shape as the single-family error below, so the two paths read alike.
        thead, _ = parse_type(target_type)
        row = sig.get(thead)
        if row is None:
            if filename and target_type is not None:
                raise RevlError(
                    filename, line,
                    f"builtin `{method}` has no form for a "
                    f"`{render_type(target_type)}` receiver "
                    f"(its receiver families: {', '.join(sorted(sig))})",
                    code="T1", category="type-mismatch")
            return None
        family, params, ret = row
    else:
        family, params, ret = sig
    thead, targs = parse_type(target_type)
    if filename and target_type is not None:
        if family == "sized" and thead not in _SIZED_HEADS:
            hint = fix = None
            fn_head, fn_args = parse_type(target_type)
            if (receiver_name and fn_head == FN_HEAD and len(fn_args) == 1
                    and parse_type(fn_args[0])[0] in _SIZED_HEADS):
                hint = (f"`{receiver_name}` is a zero-argument function returning "
                        f"`{render_type(fn_args[0])}`; call `{receiver_name}()` "
                        "to use its result as the receiver")
                fix = (f"write `{receiver_name}()` before `.{method}` to use the "
                       "function's returned value as the receiver")
            raise RevlError(filename, line,
                            f"builtin `{method}` needs a Str/Bytes/List receiver, got `{render_type(target_type)}`",
                            hint=hint, fix=fix)
        if family in ("List", "Str", "Bytes", "Int", "Int32", "Map", "Value") \
                and thead != family:
            raise RevlError(filename, line,
                            f"builtin `{method}` needs a {family} receiver, got `{render_type(target_type)}`")
    # `@elem` is the element/value parameter: a List's single argument for
    # List receivers, a Map's second (value) argument for Map receivers.
    elem = None
    if thead == "List" and targs:
        elem = targs[0]
    elif thead == "Map" and len(targs) == 2:
        elem = targs[1]
    if elem == "Never":
        # Bottom-typed receiver: the empty literal `[]` / `Map.empty()`. Its
        # element type is the checker's INFERRED BOTTOM, not a constraint this
        # call has to satisfy: `Never` is one-way, so comparing a concrete
        # argument against it in the sweep below would refuse every honest
        # `[].push("s")`. The element type is the thing to LEARN here. Take it
        # from a concrete argument and carry it in the rebuilt receiver, so
        # `[].push("s")` types as `List[Str]` and is refused where `List[Int]`
        # is expected, and so the argument sweep then checks against the
        # LEARNED element instead of against the bottom. When no argument
        # offers a concrete type (holes, unknowns), nothing is learned and the
        # receiver stays bottom-typed.
        learned = None
        for spec, actual in zip(params, arg_types):
            if not actual or _is_wildcard(actual):
                continue
            if spec == "@elem":
                learned = actual
            elif spec == "@self":
                ahead, aargs = parse_type(actual)
                if ahead == thead and aargs and not _is_wildcard(aargs[-1]):
                    learned = aargs[-1]
        if learned is not None:
            elem = learned
            target_type = format_type(
                thead, [elem] if thead == "List" else [targs[0], elem])
            targs = parse_type(target_type)[1]
    # `join` is declared on `List[Str]` (docs/stdlib-2.0.md §Str table, "join is
    # declared on List[Str]"): the separator concatenates STRING elements, and
    # the canonical way to join a `List[Int]` is `xs.map(n => n.to_str()).join`.
    # The family check above only pins the receiver head to `List`; without an
    # element constraint `[1, 2, 3].join(",")` type-checked and then diverged at
    # runtime — the py lowering `",".join([1, 2, 3])` RAISES, while ts silently
    # coerced to `"1,2,3"` (issue #549). Pinning the element to Str turns that
    # per-tier surprise into one compile error on every tier. A wildcard or
    # bottom (`[]`) element is unresolved, not wrong, so it is left alone.
    if method == "join" and thead == "List" and filename \
            and elem is not None and not _is_wildcard(elem) and elem != "Never" \
            and not compatible("Str", elem, types):
        raise RevlError(
            filename, line,
            f"builtin `join` needs a `List[Str]` receiver, got "
            f"`{render_type(target_type)}` "
            f"(join concatenates string elements; map to `Str` first, e.g. "
            f"`xs.map(n => n.to_str()).join(sep)`)",
            code="T1", category="type-mismatch")
    # `indexOf(v, from)` (issue #3512) counts code points on a Str and elements
    # on a List; a Bytes receiver has no such start index on any tier.
    if method == "indexOf" and len(arg_types) == 2 and filename \
            and thead not in _BUILTIN_OPTIONAL_LAST["indexOf"][0]:
        raise RevlError(
            filename, line,
            "builtin `indexOf` takes a start index only on a Str or List "
            f"receiver, got `{render_type(target_type)}`",
            code="T1", category="type-mismatch")
    for spec, actual in zip(params, arg_types):
        expected = {"@elem": elem, "@member": elem if thead == "List" else ("Str" if thead == "Str" else None), "@self": target_type}.get(spec, spec)
        if filename and expected and actual \
                and not compatible(expected, actual, types):
            raise mismatch(filename, line, f"builtin `{method}` argument", expected, actual,
                           why=unresolved_nominal_reason(expected, actual, types))
        if spec == "@member":
            _refuse_needle_width(method, expected, actual, filename, line)
    if ret == "@self":
        return target_type
    if ret == "@elem":
        return elem
    if ret == "Opt[@elem]":
        return f"Opt[{elem or 'Never'}]"
    return ret


def pin_hole(expr, expected: str | None, filename: str | None = None,
             where: str = "this hole") -> bool:
    """Give a typed hole the type its context expects (docs/holes.md).

    Returns True when `expr` is a hole. An annotated hole keeps its own
    annotation and is *checked* against the expectation, so `hole[Str]` in an
    `Int` position is a real diagnostic rather than a silent coercion — the
    whole point of a hole is that it carries a type it must eventually meet.
    """
    from .parser import ExprHole

    if not isinstance(expr, ExprHole):
        return False
    if expr.type is not None:
        if filename and expected and not compatible(expected, expr.type):
            raise mismatch(filename, getattr(expr, "line", 0), where,
                           expected, expr.type)
        return True
    if expected is not None and not _is_wildcard(expected):
        expr.resolved = expected
    return True


# `Int` is 64-bit two's complement (docs/arithmetic.md). The bounds live here,
# beside the checker, because a literal outside them has no tier-independent
# meaning: an arbitrary-precision host reads it exactly, wasm reads an i64 bit
# pattern, and the tiers then disagree about the same source text.
_INT64_MIN = -(2**63)
_INT64_MAX = 2**63 - 1


# Past this many digits the literal is QUOTED BY DESCRIPTION rather than by
# value. A diagnostic that pastes a five-thousand-digit number is unreadable,
# and building that string is itself a fault: CPython refuses `str(v)` past
# 4300 digits (issue #311), so the message that names the mistake becomes the
# `ValueError` the reader sees instead.
_INT_LITERAL_SHOWN_DIGITS = 40
_LOG10_2 = 0.30102999566398120  # digits per bit, for a count without str(v)


def int_literal_range_error(filename: str, line: int, *,
                            value: int | None = None,
                            digits: int | None = None) -> RevlError:
    """The one `Int`-outside-the-range diagnostic.

    Two callers, one message. The checker has the VALUE; the lexer, for a run
    of digits too long to convert at all, has only the COUNT (issue #311) —
    and a literal that long is out of range by the count alone, since i64's
    largest value has nineteen digits.
    """
    if digits is None:
        assert value is not None
        magnitude = abs(value)
        if magnitude < 10 ** _INT_LITERAL_SHOWN_DIGITS:
            shown = f"`{value}`"
        else:
            digits = int(magnitude.bit_length() * _LOG10_2) + 1
            shown = f"with about {digits} decimal digits"
    else:
        shown = f"with {digits} decimal digits"
    return RevlError(
        filename, line,
        f"Int literal {shown} is outside the 64-bit range",
        hint="`Int` is 64-bit two's complement "
             "([-9223372036854775808, 9223372036854775807]); a literal beyond the "
             "bound reads differently per tier, so it never reaches one "
             "(docs/arithmetic.md)",
    )


def _reject_int_literal_range(filename: str | None, line: int, v: int) -> None:
    """Refuse an `Int` literal outside the i64 range at compile time.

    Gated on `filename` like every definite checker refusal: the no-filename
    form is a pure type oracle and never raises.
    """
    if filename is None or _INT64_MIN <= v <= _INT64_MAX:
        return
    raise int_literal_range_error(filename, line, value=v)


def _reject_float_literal_range(filename: str | None, line: int, v: float) -> None:
    """Refuse a `Float` literal that folded to a non-finite value (issue #312).

    The lexer reads a decimal float with `float(...)`, so an exponent past the
    binary64 range (`1e999`) folds to IEEE `inf` — a value revl has no
    *spelling* for. Every emitter then prints the host's repr of that value as
    a bare word: py `inf`, rust `inff64`, java `infd`, go `float64(inf)` — an
    UNBOUND IDENTIFIER, so the program does not compile (rust/java/go) or dies
    at runtime with a `NameError` (py). TypeScript alone renders `Infinity` and
    runs, which makes the same source text mean six different things.

    That is the same argument as `_reject_int_literal_range`, one type over: a
    literal with no tier-independent meaning is refused here, where it is one
    diagnostic, instead of six behaviours. The bound is the *literal's*, not
    arithmetic's — `1e308 * 10.0` still overflows to `inf` at runtime, exactly
    as IEEE 754 says it should.
    """
    if filename is None or math.isfinite(v):
        return
    what = "infinite" if math.isinf(v) else "not a number"
    raise RevlError(
        filename, line,
        f"Float literal is {what}: it is outside the range of a 64-bit float",
        hint="`Float` is IEEE 754 binary64 (docs/arithmetic.md); a literal "
             "past its largest finite value has no spelling in revl and no "
             "single reading across tiers, so it never reaches one — write a "
             "finite literal",
    )


def bind_local(tenv: dict, name: str, t: str | None) -> None:
    """Record a local binder in a type environment, ⊥ included (issues #1903,
    #1924).

    A type environment answers *what type a name has*, never *whether the name
    is local*: an absent name falls through to the module tables in
    `ExprVar`'s inference — a nullary user-ADT case, then item 380's top-level
    `fn` as a first-class value. So a binder whose type is still unknown must
    be recorded as ⊥ rather than left out. Leaving it out is what let a
    `let`-bound local whose initialiser inferred to nothing (#1903) and a bare
    lambda parameter (#1924) resolve to a same-named top-level `fn` — in
    #1924's case a *private* one in another file, which is not even a name the
    calling file may mention. ⊥ shadows exactly as a known type does, and
    unifies with whatever the body asks of it."""
    tenv[name] = t


def _extend_arm_tenv(stmt, tenv: dict, types: dict, filename: str | None) -> None:
    """Extend a block-arm's tail scope with one of its statements.

    Only a `let`/`var` binding contributes a name the tail can read; the
    imperative statements (`while`, `if`, assignments) declare nothing at the
    block's own level, and their full check happens at lowering. A declared
    type is authoritative; otherwise the initialiser is inferred."""
    from .parser import LetStmt
    if isinstance(stmt, LetStmt):
        declared = getattr(stmt, "type", None)
        bind_local(tenv, stmt.name,
                   declared if declared is not None
                   else infer_ast(stmt.value, tenv, types, filename))


# issue #3400: lowering asks for the type of each operand of an operator
# (`_lower_pure_expr`), and `infer_ast` answers by walking the operand's whole
# subtree, so a chain of n operators cost n*n/2 inferences: 3000 `+` took over
# a minute and a half. Inside `infer_memo()` a non-raising inference is kept
# for the pass, keyed on the node, the type environment and the type table
# (by identity, all three held by the entry so no id is reused while it
# lives), so each node of an expression is inferred once. A raising
# inference (`filename` given) is never memoised: its diagnostics stay exactly
# where they were.
_INFER_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "revl_infer_memo", default=None)


@contextlib.contextmanager
def infer_memo():
    """Keep non-raising `infer_ast` answers for the duration of the block.

    Re-entrant: a nested scope shares the outermost one's memo. The caller
    owns the soundness condition: no type environment handed to `infer_ast`
    inside the block is mutated in a way that changes the type of an
    expression already inferred under it.
    """
    if _INFER_MEMO.get() is not None:
        yield
        return
    token = _INFER_MEMO.set({})
    try:
        yield
    finally:
        _INFER_MEMO.reset(token)


def infer_memo_active() -> bool:
    return _INFER_MEMO.get() is not None


def infer_ast(expr, tenv: dict, types: dict, filename: str | None = None) -> str | None:
    """Best-effort type of a parser-AST expression. With `filename`, definite
    operator/branch/argument mismatches raise; without it, never raises."""
    memo = _INFER_MEMO.get()
    if memo is None or filename is not None:
        result = _infer_ast(expr, tenv, types, filename)
        if filename:
            _refuse_no_operand(expr, result, tenv, types, filename)
        return result
    key = (id(expr), id(tenv), id(types))
    hit = memo.get(key)
    if hit is not None and hit[0] is expr and hit[1] is tenv and hit[2] is types:
        return hit[3]
    result = _infer_ast(expr, tenv, types, None)
    memo[key] = (expr, tenv, types, result)
    return result


def _infer_ast(expr, tenv: dict, types: dict, filename: str | None = None) -> str | None:
    from .parser import (
        ExprArrow, ExprBin, ExprBlockArm, ExprCall, ExprField, ExprHole,
        ExprIf, ExprIndex, ExprList, ExprLit, ExprMatch, ExprOptCall,
        ExprOptField, ExprRecord, ExprRecordUpdate, ExprUn, ExprVar, Interp,
        Lit, LIST_TRANSFORMS, desugar_list_transform,
    )

    line = getattr(expr, "line", 0)
    if isinstance(expr, ExprHole):
        # A hole *is* its expected type: whatever the checker has already
        # pinned to it (annotation or context). Unknown here is not an error
        # — the surrounding form may still supply it in check position; the
        # refusal for a hole that never learns its type is raised at lowering.
        return expr.known_type
    if isinstance(expr, (ExprLit, Lit)):
        v = expr.value
        if v is None:
            if filename:
                raise null_error(filename, line)
            return None
        if isinstance(v, bool):
            return "Bool"
        if isinstance(v, int):
            # `Int` is 64-bit two's complement and arithmetic that leaves the
            # range faults (docs/arithmetic.md). A literal outside the range
            # has no single meaning across tiers — an arbitrary-precision host
            # reads it exactly while wasm reads an i64 bit pattern — so it is
            # refused here, where it is one diagnostic instead of a behaviour
            # per tier. This is also why `Int.MIN` has no spelling: writing
            # `-9223372036854775808` negates the out-of-range literal
            # `9223372036854775808`, which this rule refuses.
            _reject_int_literal_range(filename, line, v)
            return "Int"
        if isinstance(v, float):
            # the Float twin of the bound above: `1e999` folds to `inf`, which
            # every emitter prints as an unbound name (issue #312).
            _reject_float_literal_range(filename, line, v)
            return "Float"
        if isinstance(v, str):
            return "Str"
        return None
    if isinstance(expr, Interp):
        # each `${...}` segment is an expression like any other, so it meets
        # the same checks a let initializer does (issue #2478: `${n(Box("s"))}`
        # and `${n(Box(1, 2))}` were admitted). The template itself is a Str.
        for kind, part in expr.parts:
            if kind == "expr":
                refuse_no_result(part, infer_ast(part, tenv, types, filename),
                                 tenv, types, filename, "`${...}`")
        return "Str"
    from .parser import ExprDecode, ExprEncode
    if isinstance(expr, ExprDecode):
        # issue #3611: the value is a parsed JSON value; the result is the
        # declared type or the path that does not fit it. Which types `decode`
        # can read is the lowering's expressibility gate, not this one.
        infer_ast(expr.value, tenv, types, filename)
        return f"Result[{expr.type}, {DECODE_ERROR_TYPE}]"
    if isinstance(expr, ExprEncode):
        infer_ast(expr.value, tenv, types, filename)
        return "Any"
    if isinstance(expr, ExprVar):
        if expr.name == "None":
            return "Opt[Any]"
        if expr.name in tenv:
            return tenv[expr.name]
        # a bare nullary user-ADT constructor is a value of its ADT (`let s =
        # FirstTime`). Typing it here is what lets `match FirstTime { ... }`
        # reach the case/exhaustiveness checks instead of degrading to unknown.
        # Opt/Result constructors are excluded: they are not nullary values.
        case = (types.get(CASES_KEY) or {}).get(expr.name)
        if (case is not None and case.get("payload") is None
                and not str(case.get("adt", "")).startswith(("Opt", "Result"))):
            params = generic_variant_params(case["adt"], types)
            if params:
                return generic_case_type(expr.name, case, params, None,
                                         types, filename, line)
            return case["adt"]
        # item 380 (the soundness hole): a bare reference to a top-level `fn`
        # is a first-class function value (docs/function-types.md — arrows and
        # fn names alike can be "checked, stored, passed and returned"), so it
        # has a type: the fn's function type `(params...) -> returns`. Before
        # this it inferred to `None` (unknown), and `None` short-circuits every
        # downstream compatibility check — so `return f` in a `-> Str` fn, or
        # `apply(wrong_sig_fn)`, type-checked as ANY type and silently
        # miscompiled. Typing it here is what lets the return/argument check
        # REFUSE the mismatch, while a return of a correctly function-typed
        # value (item 92/342) still passes because the types now agree. Generic
        # and unit-returning fns are left untyped (unchanged): a `_TPARAM`
        # marker must not leak into a rendered type, and a bare value use of
        # either is exotic — leaving them at `None` is a no-op, never a
        # regression.
        sig = (types.get(FNS_KEY) or {}).get(expr.name)
        if sig is not None and not sig.get("tparams") \
                and sig.get("returns") is not None:
            return format_type(FN_HEAD, list(sig["params"]) + [sig["returns"]])
        return None
    if isinstance(expr, ExprBin):
        lt = infer_ast(expr.left, tenv, types, filename)
        rt = infer_ast(expr.right, tenv, types, filename)
        if expr.op == "??":
            refuse_no_result(expr.right, rt, tenv, types, filename,
                             "the fallback of `??`", (parse_type(lt)[1] or [None])[0])
        return _binop_type(expr.op, lt, rt, filename, line, types)
    if isinstance(expr, ExprUn):
        t = infer_ast(expr.operand, tenv, types, filename)
        if expr.op == "try":
            # issue #1900: `try e` is the `Ok` payload of `e`; where it may
            # stand, and the enclosing `Err` type, are decided in lower
            head, args = parse_type(t)
            if head == "Result" and len(args) == 2:
                return args[0]
            if filename and t:
                raise mismatch(filename, line, "the operand of `try`",
                               "Result[_, _]", t)
            return None
        if expr.op == "!":
            if filename and t and t != "Bool":
                raise mismatch(filename, line, "operand of `!`", "Bool", t)
            return "Bool"
        if expr.op == "~":
            # Bitwise complement is Int32-only (item 366), matching the binary
            # bitwise operators; it does not trap. `~x == -x - 1` within the
            # 32-bit range.
            if filename and t and parse_type(t)[0] != "Int32":
                is_int = parse_type(t)[0] == "Int"
                raise RevlError(
                    filename, line,
                    f"`~` requires an `Int32` operand, got `{render_type(t)}`",
                    hint=("bitwise `~` is Int32-only — narrow with `.to_int32()` "
                          "(docs/arithmetic.md)") if is_int else
                         "bitwise `~` is Int32-only (docs/arithmetic.md)",
                    code="T1", category="type-mismatch")
            return "Int32"
        if filename and t and t not in _NUMERIC:
            raise mismatch(filename, line, "operand of unary `-`", "Int", t)
        return t
    if isinstance(expr, ExprField):
        target = infer_ast(expr.target, tenv, types, filename)
        thead, targs = parse_type(target)
        if filename and thead == "Opt":
            raise opt_escape_error(filename, line, f"field access `.{expr.name}`",
                                   target, targs[0] if targs else None,
                                   alt=f"?.{expr.name}")
        if expr.name == "length" and (thead in _SIZED_HEADS):
            return "Int"
        # item 380: a field read off a value whose static type is `Any`/`Value`
        # (the erased-dynamic types — a parsed JSON body, `json_parse`'s result)
        # is the 279/299 silent-divergence class: py raises `KeyError` on an
        # absent key, ts yields `undefined`, and neither is a defensible total
        # answer for a field the author declared present. REFUSE it here so the
        # divergence is a compile error, not a runtime surprise, and point the
        # author at the two designed surfaces: cast to a record (an `Opt[T]`
        # field then reads TOTAL — `let e: E = v; e.kind ?? default`), or walk
        # the erased value with the total shape accessors (stdlib/value.rvl:
        # `value_is_object` / `value_opt` / `value_field_or`).
        if filename and thead in ("Any", "Value"):
            raise RevlError(
                filename, line,
                f"field read `.{expr.name}` on a value of type "
                f"`{render_type(target)}` — an erased value has no known fields",
                hint=("bind it to a record type first "
                      f"(`let e: SomeRecord = …; e.{expr.name}` — an `Opt[T]` "
                      "field then reads back the empty Opt on absence), or walk "
                      "it with stdlib/value.rvl (`value_is_object(v)`, "
                      f"`value_opt(v, \"{expr.name}\")`, `value_field_or`)"),
                code="T1", category="type-mismatch")
        struct = structural_fields(target)
        if struct is not None:
            # a read through an anonymous record binding is checked too (item 71)
            if filename and expr.name not in struct:
                raise RevlError(filename, line,
                                f"`{render_type(target)}` has no field `{expr.name}` "
                                f"(fields: {', '.join(sorted(struct)) or 'none'})")
            return struct.get(expr.name)
        spec = types.get(target or "")
        if spec is not None and spec.get("kind") == "record":
            fields = spec.get("fields", {})
            if filename and expr.name not in fields:
                raise RevlError(filename, line,
                                f"`{render_type(target)}` has no field `{expr.name}` "
                                f"(fields: {', '.join(sorted(fields)) or 'none'})")
            return fields.get(expr.name)
        return None
    if isinstance(expr, (ExprOptField, ExprOptCall)):
        # `a?.b` short-circuits on absence, so it *requires* an optional on the
        # left and always yields an optional on the right. On a non-optional it
        # is dead syntax the strict tiers cannot render (Rust/Java have no
        # `?.` on a plain value); the result staying `Opt[...]` is what keeps
        # the inner type from escaping the wrapper.
        target = infer_ast(expr.target, tenv, types, filename)
        thead, targs = parse_type(target)
        member = expr.name if isinstance(expr, ExprOptField) else expr.method
        if filename and target and not _is_wildcard(target) and thead != "Opt":
            raise RevlError(
                filename, line,
                f"`?.` needs an optional on the left, got `{render_type(target)}`",
                hint=f"`{render_type(target)}` is always present, so the short-circuit is "
                     f"dead — write `.{member}` (syntax-2.0 §2)",
                code="T1", category="type-mismatch",
            )
        if thead != "Opt":
            return None
        inner = targs[0] if targs else None
        if isinstance(expr, ExprOptCall):
            args = [infer_ast(a, tenv, types, filename) for a in expr.args]
            result = builtin_check(expr.method, inner, args, filename, line, types)
        else:
            spec = types.get(inner or "")
            ihead, _ = parse_type(inner)
            if inner == "Opt" or ihead == "Opt":
                result = None
            elif member == "length" and ihead in _SIZED_HEADS:
                result = "Int"
            elif spec is not None and spec.get("kind") == "record":
                fields = spec.get("fields", {})
                if filename and member not in fields:
                    raise RevlError(filename, line,
                                    f"`{render_type(inner)}` has no field `{member}` "
                                    f"(fields: {', '.join(sorted(fields)) or 'none'})")
                result = fields.get(member)
            else:
                result = None
        if result is None:
            return None
        # already-optional inner results are not double-wrapped
        return result if parse_type(result)[0] == "Opt" else f"Opt[{result}]"
    if isinstance(expr, ExprIndex):
        target = infer_ast(expr.target, tenv, types, filename)
        it = infer_ast(expr.index, tenv, types, filename)
        refuse_no_result(expr.target, target, tenv, types, filename,
                         "index `[...]`")
        refuse_mixed_list(expr.target, tenv, types, filename)
        thead, targs = parse_type(target)
        if filename and thead == "Opt":
            raise opt_escape_error(filename, line, "index `[...]`", target,
                                   targs[0] if targs else None)
        if filename and thead == "Str":
            # `Str` is not indexable: the spec's string surface is `charAt` /
            # `charCodeAt` / `slice` (docs/stdlib-2.0.md). Rust indexes bytes
            # (E0277 for an integer index) and Java has no operator at all, so
            # `s[0]` is not portable even where Python and TS accept it.
            raise RevlError(
                filename, line,
                "`Str` has no index operator — `[...]` indexes a `List` only",
                hint="use `s.charAt(i)` for the character (or `s.slice(i, j)` "
                     "for a substring, `s.charCodeAt(i)` for the code point) "
                     "— docs/stdlib-2.0.md",
                code="T1", category="type-mismatch",
            )
        if filename and it and thead in ("List", "Str") and it != "Int":
            raise mismatch(filename, line, "index", "Int", it)
        if thead == "List":
            return targs[0] if targs else None
        if thead == "Map":
            # issue #2949: a `Map[K, V]` subscript yields `V`, so an operand
            # read out of a map is a `Float`/`Int32`/`Int` like any other.
            # Without this the equality site saw an unknown type and never
            # marked `m["a"] == 3` for the mixed-width widening, so TypeScript
            # compared a number with a bigint and rust/java disagreed with
            # python. A `List` read has answered its element type here for the
            # same reason.
            return targs[1] if len(targs) > 1 else None
        if thead == "Str":
            return "Str"
        return None
    if isinstance(expr, ExprIf):
        refuse_no_result(expr.cond, infer_ast(expr.cond, tenv, types, filename),
                         tenv, types, filename, TERNARY_COND_WHERE)
        a = infer_ast(expr.then, tenv, types, filename)
        b = infer_ast(expr.otherwise, tenv, types, filename)
        # a branch calling a `fn` that states no result has nothing to disagree
        # with: the position decides whether a value was needed (issue #4161)
        if filename and a and b and join(a, b, types) is None \
                and not _states_no_result(expr.then, a, tenv, types) \
                and not _states_no_result(expr.otherwise, b, tenv, types):
            raise RevlError(filename, line,
                            f"ternary branches disagree: `{render_type(a)}` vs `{render_type(b)}`")
        return join(a, b, types)
    if isinstance(expr, ExprList):
        item = None
        for e in expr.items:
            t = infer_ast(e, tenv, types, filename)
            item = t if item is None else join(item, t, types)
        return f"List[{item}]" if item else "List[Never]"
    if isinstance(expr, ExprRecord):
        # An anonymous literal infers a STRUCTURAL record type from its fields
        # (item 71). At a declared boundary `check_ast` still names the literal
        # against the expected nominal record directly; this type is what lets
        # an update `{ a | f = e }` on a `let`-bound literal be field-checked
        # instead of escaping. A field whose own type is unknown degrades to
        # `Any` in the shape, keeping the record's other fields checkable.
        shape: dict[str, str | None] = {}
        for name, value in expr.fields:
            shape[name] = infer_ast(value, tenv, types, filename)
        return format_structural(shape)
    if isinstance(expr, ExprRecordUpdate):
        # docs/records.md §3: `base` must carry a record type; every updated
        # field must exist there and its replacement must match the declared
        # field type. The result's type is `base`'s type.
        base_t = infer_ast(expr.base, tenv, types, filename)
        if base_t is None:
            for _, value in expr.updates:
                infer_ast(value, tenv, types, filename)
            return None
        # A structural base (an anonymous `let`-bound literal, item 71) is
        # field-checked against its own shape — the same three §3 rules, named
        # against the structural type. This is the path that used to escape.
        struct = structural_fields(base_t)
        # issue #3844: an APPLIED generic record (`Box[Int]`) resolves at its
        # instantiation - `nominal_record_fields` looks the HEAD up and
        # substitutes the type arguments into the declared field types, so
        # `{ b | n = e }` on a `Box[Int]` base is checked like the non-generic
        # case. The old `types.get(base_t)` looked the whole applied name up
        # and never found it, so every generic record instance was refused.
        nominal = nominal_record_fields(base_t, types)
        if struct is not None:
            declared = struct
        elif nominal is not None:
            declared = nominal
        else:
            declared = None
        # Without a filename this is the non-raising oracle: report the type
        # when it is soundly known, otherwise bow out.
        if filename is None:
            if declared is not None:
                for name, value in expr.updates:
                    if name in declared:
                        infer_ast(value, tenv, types, filename)
                    else:
                        return None
                return base_t
            for _, value in expr.updates:
                infer_ast(value, tenv, types, filename)
            return None
        if declared is not None and struct is not None:
            for name, value in expr.updates:
                if name not in declared:
                    raise RevlError(
                        filename, line,
                        f"record update names `{name}`, which is not a field of "
                        f"`{render_type(base_t)}`",
                        hint=fields_hint(declared),
                    )
                check_ast(value, declared.get(name), tenv, types, filename,
                          f"update of field `{name}`")
            return base_t
        if declared is None:
            raise RevlError(
                filename, line,
                f"record update requires a record type, "
                f"`{render_type(base_t) or 'unknown'}` is not one",
                hint="`{r | f = e}` copies `r` with field `f` replaced — it only "
                     "applies to a named record type, applied generics included "
                     "(docs/records.md §2)",
            )
        for name, value in expr.updates:
            if name not in declared:
                raise RevlError(
                    filename, line,
                    f"record update names `{name}`, which is not a field of "
                    f"`{render_type(base_t)}`",
                    hint=fields_hint(declared),
                )
            check_ast(value, declared.get(name), tenv, types, filename,
                      f"update of field `{name}`")
        return base_t
    if isinstance(expr, ExprBlockArm):
        inner = dict(tenv)
        for stmt in expr.stmts:
            _extend_arm_tenv(stmt, inner, types, filename)
        return infer_ast(expr.tail, inner, types, filename)
    if isinstance(expr, ExprCall):
        arg_types = [infer_ast(a, tenv, types, filename) for a in expr.args]
        if isinstance(expr.callee, ExprVar):
            name = expr.callee.name
            # a local of function type shadows everything else: `let g = ...`
            # / a `(Int) -> Int` parameter is the callee, not a same-named
            # top-level fn or ADT case. Both spellings of a function type are
            # the callee and both are CHECKED by `call_function_value` here:
            # `is_function_type` covers `->` and `Fn[...]`, so admitting the
            # generic spelling cannot leave a call unchecked (issue #2544).
            local = tenv.get(name)
            head = parse_type(local)[0]
            if is_function_type(local):
                return call_function_value(expr, local, f"`{name}`", arg_types,
                                           tenv, types, filename, line)
            # issue #2544: a binder whose type is NOT a function cannot be the
            # callee, so this call names the same-named module `fn`/`extern`/
            # case and silently drops the binding. Refuse it by type, but only
            # when such a callable actually EXISTS: with none there is no
            # fall-through to refuse, and the ordinary checks own the call.
            # A function-typed binder never reaches this guard: both spellings
            # return at the arm above.
            # `Any`/`Value` are erased dynamic types that may hold a function,
            # `Never` is the uninhabited bottom (a call on it is vacuous), and
            # a still-unknown binder is ⊥, so none of them is "definitely not
            # a function".
            if (filename and local is not None
                    and not is_function_type(local)
                    and head not in _OPEN_CALLABLE_HEADS
                    and names_a_module_callee(name, types)):
                refuse_call_on_non_function(name, local, filename, line)
            check_case_call_arity(expr, tenv, types, filename)
            case = (types.get(CASES_KEY) or {}).get(name)
            params = generic_variant_params(case and case["adt"], types)
            if case is not None and params:
                # issue #2402: a generic case binds its ADT's parameters from
                # the argument, as a generic record's fields do.
                return generic_case_type(name, case, params,
                                         arg_types[0] if arg_types else None,
                                         types, filename, line)
            if case is not None:
                if filename and case["payload"] and arg_types and arg_types[0] and \
                        not compatible(case["payload"], arg_types[0], types):
                    raise mismatch(filename, line, f"`{name}(...)` payload",
                                   case["payload"], arg_types[0],
                                   why=unresolved_nominal_reason(
                                       case["payload"], arg_types[0], types))
                if case["payload"] and arg_types and expr.args:
                    if case["adt"] in types:
                        refuse_no_result(expr.args[0], arg_types[0], tenv, types,
                                         filename, f"`{name}(...)` payload",
                                         case["payload"])
                    refuse_nested_widening(
                        expr.args[0], case["payload"], arg_types[0], tenv,
                        types, filename, f"`{name}(...)` payload")
                # A case call with NO argument. With a filename,
                # `check_case_call_arity` above refuses it at a payload case
                # (issue #2447). Without one (an inference-only probe) it still
                # reaches here, so the only question is what it infers. For a
                # user ADT that is `case["adt"]` below and there is nothing to
                # read; for the three builtin cases it used to be
                # `arg_types[0]`, which on an empty list threw a bare
                # `IndexError` out of the checker.
                #
                # `Any` is the answer the two lines already reach for when an
                # argument's type cannot be worked out, and a missing argument
                # is that same absence of information, so it needs no second
                # rule, just the guard the list read never had. Found by
                # tools/fuzz_frontend.py.
                first = arg_types[0] if arg_types else None
                if name == "Some":
                    return f"Opt[{first or 'Any'}]"
                if name == "Ok":
                    return f"Result[{first or 'Any'}, Any]"
                if name == "Err":
                    return f"Result[Any, {first or 'Any'}]"
                return case["adt"]
            sig = (types.get(FNS_KEY) or {}).get(name)
            if sig is not None:
                params = sig["params"]
                # roadmap item 187: a call may omit trailing defaulted
                # parameters. `required` is the count of leading parameters
                # without a default; anything from `required` to `len(params)`
                # arguments is well-formed. Signatures with no defaults keep
                # `required == len(params)`, so the check is unchanged for them.
                required = sig.get("required", len(params))
                if filename:
                    if not (required <= len(expr.args) <= len(params)):
                        rendered = ", ".join(render_type(p) or "_"
                                             for p in params) or "no arguments"
                        want = (f"{len(params)}" if required == len(params)
                                else f"{required} to {len(params)}")
                        raise RevlError(
                            filename, line,
                            f"`{name}` takes {want} argument(s), "
                            f"{len(expr.args)} given",
                            hint=f"`{name}` is declared `({rendered})`"
                                 + ("" if required == len(params) else
                                    " — trailing parameters with a default may be "
                                    "omitted, but revl calls are positional so only "
                                    "trailing arguments can be dropped"),
                            code="T1", category="type-mismatch",
                        )
                if not sig.get("tparams"):
                    # a hole in argument position learns its type from the
                    # declared parameter (docs/holes.md). Monomorphic
                    # signatures only: a generic `T` position would pin a
                    # wildcard, and a hole never takes a type it cannot mean.
                    for param_type, arg in zip(params, expr.args):
                        pin_hole(arg, param_type)
                    _check_arrow_args(expr.args, params, tenv, types, filename,
                                      f"`{name}(...)`")
                    if filename:
                        for i, (p, a) in enumerate(zip(params, arg_types)):
                            if p and a and not compatible(p, a, types):
                                raise mismatch(filename, line,
                                               f"argument {i + 1} of `{name}(...)`", p, a,
                                               why=unresolved_nominal_reason(p, a, types))
                        for i, (p, a, arg) in enumerate(
                                zip(params, arg_types, expr.args)):
                            refuse_no_result(arg, a, tenv, types, filename,
                                             f"argument {i + 1} of `{name}(...)`", p)
                            refuse_nested_widening(
                                arg, p, a, tenv, types, filename,
                                f"argument {i + 1} of `{name}(...)`")
                    return call_returns(sig)
                # generic: instantiate the signature against this call's
                # arguments rather than letting every `T` position pass
                subst: dict = {}
                for i, (p, a) in enumerate(zip(params, arg_types)):
                    if unify(p, a, subst, types):
                        continue
                    if not filename:
                        return None
                    bound = substitute(p, subst)
                    raise mismatch(filename, line,
                                   f"argument {i + 1} of `{name}(...)`", bound, a,
                                   why=unresolved_nominal_reason(bound, a, types))
                inst = [substitute(p, subst) for p in params]
                _check_arrow_args(expr.args, inst, tenv, types, filename,
                                  f"`{name}(...)`")
                for i, (p, a, arg) in enumerate(zip(inst, arg_types, expr.args)):
                    if not (_mentions_unit(a) and _carries(params[i], sig["returns"])):
                        refuse_no_result(arg, a, tenv, types, filename,
                                         f"argument {i + 1} of `{name}(...)`",
                                         params[i])
                    refuse_nested_widening(arg, p, a, tenv, types, filename,
                                           f"argument {i + 1} of `{name}(...)`")
                return substitute(call_returns(sig), subst)
        if isinstance(expr.callee, ExprField):
            # a constructor form (`Map.new()`, `Pool.open(..)`) infers the
            # *family* — that is what lets receiver-form calls on the bound
            # value be checked against the stub surface (_HOST_FAMILIES)
            if isinstance(expr.callee.target, ExprVar):
                ctor_root = expr.callee.target.name or ""
                # the Map VALUE constructor (docs/stdlib-2.0.md §Map): the
                # empty map is `Map[Str, Never]` — bottom-typed, so it flows
                # into any `Map[Str, V]` exactly as the untyped `[]` flows
                # into any `List[T]`. Deliberately checked BEFORE the host
                # family: `empty` is not a host verb and never will be
                # (namespace disjointness is pinned by test).
                if ctor_root == "Map" and expr.callee.name == "empty":
                    if filename and arg_types:
                        raise RevlError(
                            filename, line,
                            f"`Map.empty()` takes no arguments, {len(arg_types)} given",
                            hint="build up an empty map with `set`: "
                                 "`Map.empty().set(\"k\", v)`",
                        )
                    return "Map[Str, Never]"
                ctor = _HOST_FAMILIES.get(ctor_root)
                if ctor is not None and expr.callee.name in ctor:
                    dotted = f"{expr.callee.target.name}.{expr.callee.name}"
                    host_check(dotted, arg_types, filename, line)
                    return expr.callee.target.name
            target_t = infer_ast(expr.callee.target, tenv, types, filename)
            # item 383: receiver-first list transforms (`xs.map(f)` etc.)
            # desugar to their generic free function so the existing
            # generic-call + arrow-argument inference types them; a builtin
            # sig cannot express `map`'s result `List[<f's return>]`. Skipped
            # for a host-family receiver — that stays on the host stub surface.
            if (expr.callee.name in LIST_TRANSFORMS
                    and target_t not in _HOST_FAMILIES):
                return infer_ast(desugar_list_transform(expr), tenv, types,
                                 filename)
            receiver_name = (expr.callee.target.name
                             if isinstance(expr.callee.target, ExprVar) else None)
            refuse_mixed_list(expr.callee.target, tenv, types, filename)
            refuse_no_result(expr.callee.target, target_t, tenv, types, filename,
                             f"the receiver of `{expr.callee.name}`")
            result = builtin_check(expr.callee.name, target_t, arg_types, filename,
                                   line, types, receiver_name=receiver_name)
            for arg, a in zip(expr.args, arg_types):
                refuse_no_result(arg, a, tenv, types, filename,
                                 f"builtin `{expr.callee.name}` argument", target_t)
            return result
        # any other callee expression: an arrow applied in place, a function
        # value read out of a `let` chain, …
        callee_t = infer_ast(expr.callee, tenv, types, filename)
        if is_function_type(callee_t):
            return call_function_value(expr, callee_t, IN_PLACE_CALLEE,
                                       arg_types, tenv, types, filename, line)
        return None
    if isinstance(expr, ExprMatch):
        result = None
        scrutinee_t = infer_ast(expr.scrutinee, tenv, types, filename)
        refuse_no_result(expr.scrutinee, scrutinee_t, tenv, types, filename,
                         SCRUTINEE_WHERE)
        spec = _scrutinee_spec(types, scrutinee_t)
        # Index the variant's case table once (name -> payload) instead of
        # rescanning `spec["cases"]` for every arm — O(arms + cases), not
        # O(arms x cases). A duplicate case name keeps the last payload, exactly
        # as the prior last-write-wins scan did.
        cases_by_name = (
            {case["name"]: case["payload"] for case in spec.get("cases", [])}
            if spec is not None and spec.get("kind") == "variant" else None)
        for pattern, bind, body in expr.arms:
            inner = dict(tenv)
            if bind is not None:
                bind_local(inner, bind,
                           match_arm_payload(cases_by_name, scrutinee_t, pattern))
            t = infer_ast(body, inner, types, filename)
            result = t if result is None else join(result, t, types)
        return result
    if isinstance(expr, ExprArrow):
        # item 75(a) §3.1 — an arrow in *inference* position has no expected
        # type to read its parameters off, so each parameter is its written
        # annotation or ⊥ (unknown), and the result is the written return
        # annotation or, when the body cannot depend on a ⊥ parameter (§3.2),
        # what the body infers to.
        #
        # An arrow ALWAYS types, as a function type with every ⊥ rendered
        # `Any`. Returning `None` here (which is what a single bare parameter
        # used to do) threw away the arity too, and arity is purely syntactic
        # and never in doubt — that is what let `let f = (x) => "s"` pass its
        # `Str` into an `Int` position, and `f(1, 2, 3)` compile, in silence.
        #
        # The body is typed either way: it is an ordinary expression over the
        # enclosing scope, and skipping it let every check above leak.
        # Parameters shadow into the unknown; free variables keep their types.
        refuse_self_declared_async(expr, filename)
        if getattr(expr, "param_types", None) is not None:
            # A checking position already resolved this node — a `let`, a
            # `return` or a call argument is checked and then *inferred*, the
            # same object twice. The position wins over the annotation (§3.1)
            # and its result is already recorded, so re-deriving from the
            # written annotations alone here would throw it away again.
            #
            # `resolved_type` and not a rebuild from `param_types`/`returns`:
            # those two are the IR's spelling, with the implicit-type-parameter
            # marker stripped, and this value goes back into `unify` at the
            # enclosing call site. An unsolved `?B` rebuilt as `B` is a
            # concrete opaque nominal, and unification binds it.
            return expr.resolved_type
        annotations = arrow_annotations(expr)
        inner = dict(tenv)
        for param, ptype in zip(expr.params, annotations):
            # item 75(a) §3.1 / issue #1924: the bare parameter is ⊥, not
            # absent — it is still this body's local, and it must shadow an
            # outer name of the same spelling rather than fall through to it.
            bind_local(inner, param, ptype)
        independent = not arrow_depends_on_unknown_param(expr, annotations)
        written_return = getattr(expr, "written_returns", None)
        if written_return and independent and filename:
            # the annotation is a claim about the body, so check it — but only
            # where the body cannot mention a ⊥ parameter. Under a ⊥ parameter
            # the body's type is `Any`-infected (or half-solved, §3.2), so the
            # check could only pass vacuously or misfire.
            check_ast(expr.body, written_return, inner, types, filename,
                      ARROW_BODY_WHERE)
            returns = written_return
        else:
            # the body is walked either way — it is an ordinary expression over
            # the enclosing scope, and skipping it let every check above leak
            body_t = infer_ast(expr.body, inner, types, filename)
            # §3.2: inferring a result from a body typed under unknown
            # parameters is not sound — `[x]` infers `List[Never]` and
            # `{ a: x }` infers `{a: Any}`, half-solved types that look known
            # and are not. So the result stays ⊥ whenever a ⊥ parameter occurs
            # free in the body. `(x) => x + 1` keeps behaving exactly as it
            # does today; `(x) => "s"` does not.
            returns = written_return or (body_t if independent else None)
        return _resolve_arrow(expr, list(annotations), returns)
    return None


# How a refusal names an arrow's body checked against its written return, and
# an arrow applied in place, in both strata (issue #2515).
ARROW_BODY_WHERE = "the body of this arrow (from its return annotation)"
IN_PLACE_CALLEE = "this call's callee"


def arrow_type_key(node: dict) -> str:
    """The type-environment key under which the component lowering records
    the function type of a stratum-3 arrow it lowered to `node`. The node
    carries no signature of its own (item 75(a) §4: the IR does not move), so
    the type sits beside it, keyed on the node, where `infer_ir` reads it
    (issue #2579); same shape as the `req.` and `config.` keys."""
    return f"arrow.{id(node)}"


def arrow_annotations(expr) -> list:
    """The author's `(v: Int) => ...` parameter annotations, one per
    parameter (None where the parameter was written bare)."""
    written = list(getattr(expr, "written_param_types", None) or [])
    written += [None] * (len(expr.params) - len(written))
    return written[:len(expr.params)]


def arrow_depends_on_unknown_param(expr, resolved: list) -> bool:
    """Does a ⊥ (still unknown) parameter occur free in the arrow's body?

    item 75(a) §3.2, the bottom-parameter-independence rule. Syntactic,
    decidable and deliberately conservative: it refuses to name a result that
    a parameter of unknown type could have shaped, and it under-approximates
    (`(x) => str_of(x)` has a result that provably does not depend on `x`, and
    this rule still declines it — widening needs a dependency analysis)."""
    unknown = {name for name, t in zip(expr.params, resolved) if not t}
    if not unknown:
        return False
    return bool(unknown & _free_names(expr.body, frozenset()))


def _free_names(expr, bound: frozenset) -> set:
    """Every variable name read in `expr` and not shadowed by an inner binder.

    Recursion is over dataclass *fields* rather than a hand-written list of
    child attributes, so an expression node this module has never heard of is
    still descended into. Missing an occurrence would let §3.2 name a result
    it must not name, so the walk errs towards visiting too much."""
    from .parser import ExprArrow, ExprBlockArm, ExprMatch, ExprVar, LetStmt

    if expr is None or isinstance(expr, (str, int, float, bool)):
        return set()
    if isinstance(expr, (list, tuple)):
        found: set = set()
        for item in expr:
            found |= _free_names(item, bound)
        return found
    if isinstance(expr, ExprVar):
        return set() if expr.name in bound else {expr.name}
    if isinstance(expr, ExprArrow):
        return _free_names(expr.body, bound | frozenset(expr.params))
    if isinstance(expr, ExprMatch):
        found = _free_names(expr.scrutinee, bound)
        for _, bind, body in expr.arms:
            inner = bound | (frozenset([bind]) if bind is not None else frozenset())
            found |= _free_names(body, inner)
        return found
    if isinstance(expr, ExprBlockArm):
        # Only a `let` contributes a name the rest of the block can read (the
        # imperative statements declare nothing at the block's own level), so
        # only a `let` shadows here — treating an assignment's target as a
        # binder would *hide* an occurrence, which is the unsafe direction.
        # Every statement is walked generically for the expressions it holds.
        inner = set(bound)
        found = set()
        for stmt in expr.stmts:
            found |= _free_names(stmt, frozenset(inner))
            if isinstance(stmt, LetStmt) and isinstance(stmt.name, str):
                inner.add(stmt.name)
        return found | _free_names(expr.tail, frozenset(inner))
    if not dataclasses.is_dataclass(expr):
        return set()
    found = set()
    for f in dataclasses.fields(expr):
        found |= _free_names(getattr(expr, f.name, None), bound)
    return found


def _mentions_async(type_: str | None) -> bool:
    """Does `type_` name `Async[...]` anywhere inside it?

    Well-formedness confines `Async` to a function type's return, so this is
    the whole of "at the top level or as the return of a function type it
    names" (item 75(a) rule C1) with no case analysis."""
    if not type_:
        return False
    head, args = parse_type(type_)
    if head == "Async":
        return True
    return any(_mentions_async(a) for a in args)


def refuse_self_declared_async(expr, filename: str | None) -> None:
    """Rule C1 — colour is positional; an arrow may not declare its own.

    `"async": true` on a lowered arrow is not a label, it is a *certificate*
    that some declaration promised to await the arrow: `_refuse_leaky_pure_arrow`
    skips a flagged arrow, and callee collection with `stop_async_arrows` stops
    descending at one. A written `Async[...]` return annotation would forge that
    certificate with no consumer behind it, laundering arbitrary nested async
    reach out of the enclosing scope's reach set. So the annotation is refused
    at the source, and rule C2 (asserted at the lowering site) keeps
    `written_returns` out of the flag."""
    written = getattr(expr, "written_returns", None)
    if not filename or not _mentions_async(written):
        return
    raise RevlError(
        filename, getattr(expr, "line", 0) or 0,
        "an arrow may not declare its own async colour",
        hint="an arrow is coloured by the position it flows into, e.g. "
             "`let g: (Int) -> Async[Str] = ...` or a parameter declared "
             "`(Int) -> Async[Str]`, because that declaration is what makes "
             "the consumer await it (docs/function-types.md, "
             "docs/design/async-function-values.md)",
        code="A1", category="async-propagation",
    )


def _resolve_arrow(expr, param_types: list, returns: str | None) -> str:
    """Record an arrow's now-known parameter/return types on the AST node and
    return its function type.

    Lowering reads these back off the node (`lower.py::_lower_pure_expr`), so
    the types the checker recovered are exactly the ones that reach the IR and
    the backends; an unknown component stays `None` on the node — which is what
    lets lowering tell a complete signature from a partial one (item 75(a) §4)
    — and renders `Any` in the function type the checker hands back."""
    # `render_type` strips the implicit-type-parameter marker: the IR carries
    # the author's spelling, and the marker never leaves the checker (see
    # "type parameters" above). Without it, checking an arrow against an
    # uninstantiated `(T) -> T` would write `?T` into the IR.
    expr.param_types = [render_type(p) for p in param_types]
    expr.returns = render_type(returns)
    # …and the checker's own view of the same resolution keeps the marker. An
    # arrow checked against a generic position resolves to `?B`, which is a
    # *wildcard*; it has to stay one, because a `return`/`let` is checked and
    # then inferred — the same node twice — and the second pass hands this type
    # to `unify`. Reconstructing it from the stripped fields instead offered
    # unification the opaque nominal `B`, which it dutifully bound `?B := B`;
    # that is how `map_([1, 2], n => n + 1)` came to check its arrow body
    # against `B` and refuse an `Int`.
    expr.resolved_type = format_type(
        FN_HEAD, [p or "Any" for p in param_types] + [returns or "Any"])
    return expr.resolved_type


def _check_arrow_args(args, params, tenv: dict, types: dict,
                      filename: str | None, what: str) -> None:
    """Give arrow arguments their checking position.

    The generic argument loop compares *inferred* types, and an un-annotated
    arrow infers to nothing — so an arrow handed to a `fn` would stay both
    unchecked and untyped. Checking it against the declared parameter type is
    what types it, and what puts its parameter/return types on the AST node
    for lowering."""
    from .parser import ExprArrow

    if not filename:
        return
    for i, (arg, param) in enumerate(zip(args, params)):
        phead, pargs = parse_type(param)
        if isinstance(arg, ExprArrow) and is_function_type(param):
            check_ast(arg, param, tenv, types, filename,
                      f"argument {i + 1} of {what}")
        elif not isinstance(arg, ExprArrow) and phead == FN_HEAD and pargs \
                and parse_type(pargs[-1])[0] == "Async":
            # item 92 v1: only an arrow may flow into an async parameter — a
            # bare value would need an `as_async` coercion wrapper the blocking
            # backends do not yet erase (a filed follow-up).
            raise RevlError(
                filename, getattr(arg, "line", 0) or 0,
                f"argument {i + 1} of {what} is declared "
                f"`{render_type(param)}` (async), but only an arrow may be "
                "passed into an async parameter in v1",
                hint="wrap it in an arrow, e.g. `x => f(x)`, so the emitter can "
                     "place the async boundary "
                     "(docs/design/async-function-values.md)",
                code="A1", category="async-propagation",
            )


def case_payload_arity(name: str, case: dict) -> int:
    """How many payload arguments a call of case `name` takes: 0 or 1.

    The case table records the built-in `Opt`/`Result` cases with no payload
    type (their result is parametric), so their count cannot be read off it:
    of those, only `None` is nullary."""
    if str(case.get("adt") or "").startswith(("Opt[", "Result[")):
        return 0 if name == "None" else 1
    return 0 if case.get("payload") is None else 1


def check_case_call_arity(expr, tenv: dict, types: dict,
                          filename: str | None) -> None:
    """Refuse a variant case call with the wrong number of payload arguments.

    Issue #2447: `Box(1, 2)` for `Box(Int)`, `Pp()` for `Pp(Int)`, `Qq(1)` for
    a nullary `Qq` and `Some(1, 2)` were all admitted, and only some backends
    noticed. A case carries at most one payload, so a call takes exactly 0 or
    1 arguments. Anything that is not a call of a case (a local of function
    type shadows the case name) is left alone."""
    from .parser import ExprCall, ExprVar
    if not filename or not isinstance(expr, ExprCall) \
            or not isinstance(expr.callee, ExprVar):
        return
    name = expr.callee.name
    if is_function_type(tenv.get(name)):
        return
    case = (types.get(CASES_KEY) or {}).get(name)
    if case is not None:
        check_case_arity(name, case, len(expr.args), filename,
                         getattr(expr, "line", 0))


def builtin_case_call_type(node: dict, tenv: dict, types: dict, services: dict,
                           filename: str | None, line: int) -> str | None:
    """The type of a lowered `Some(x)` / `Ok(x)` / `Err(e)` call, as
    `infer_ast` types the same call: `Opt[T]`, `Result[T, Any]`,
    `Result[Any, E]`, with `Any` for an argument it cannot type.

    Issue #2483: the IR `call` arm typed these as nothing, so
    `effect put(Some("x"))` met a declared `Opt[Int]` parameter unjudged in a
    component while a `fn` body refused it. None for any other call. A local
    that shadows the case name never reaches here: every stratum lowers its
    call as a `call` on a `name` node carrying the local's escape (`Some_`),
    which `local_function_call_type` types (issue #2490)."""
    callee = node.get("callee")
    if not isinstance(callee, dict) or callee.get("kind") != "var":
        return None
    name = callee.get("name")
    if name not in ("Some", "Ok", "Err"):
        return None
    case = (types.get(CASES_KEY) or {}).get(name)
    if case is None or not str(case.get("adt") or "").startswith(
            ("Opt[", "Result[")):
        return None
    args = node.get("args") or []
    first = infer_ir(args[0], tenv, types, services, filename, line) \
        if args else None
    for extra in args[1:]:
        infer_ir(extra, tenv, types, services, filename, line)
    return builtin_case_result(name, first)


def builtin_case_result(name: str, first: str | None) -> str:
    """`Opt[T]` / `Result[T, Any]` / `Result[Any, E]` for a built-in case
    call whose argument types as `first` (`Any` when it is unknown)."""
    if name == "Some":
        return f"Opt[{first or 'Any'}]"
    if name == "Ok":
        return f"Result[{first or 'Any'}, Any]"
    return f"Result[Any, {first or 'Any'}]"


def check_case_arity(name: str, case: dict, given: int, filename: str,
                     line: int) -> None:
    """Raise the issue #2447 refusal when `given` is not `name`'s payload
    count. Shared by the AST checker and the component-body IR sweep."""
    want = case_payload_arity(name, case)
    if want == given:
        return
    payload = render_type(case.get("payload"))
    if want == 0:
        hint = f"`{name}` carries no payload: write `{name}` on its own"
    elif payload:
        hint = f"`{name}` carries one `{payload}` payload: write `{name}(value)`"
    else:
        hint = f"`{name}` carries one payload: write `{name}(value)`"
    raise RevlError(
        filename, line,
        f"variant case `{name}` takes {want} payload "
        f"argument{'' if want == 1 else 's'}, {given} given",
        hint=hint, code="T1", category="type-mismatch",
    )


#: Binder types that must not be judged "definitely not a function": a call on
#: one is left to the ordinary checks. `Any`/`Value` are erased dynamic types
#: that can hold a function value. `Never` is the uninhabited bottom: nothing
#: inhabits it, so a call on a `Never` binder is vacuous rather than a
#: fall-through to a module callable, and refusing it is a false refusal. A
#: binder of no known type (⊥, absent from the environment) takes the same
#: lenient path.
_OPEN_CALLABLE_HEADS = frozenset(("Any", "Value", "Never"))


def names_a_module_callee(name: str, types: dict) -> bool:
    """True if a bare `name(...)` could be a same-named module `fn`/extern
    (`FNS_KEY`) or ADT case constructor (`CASES_KEY`).

    Issue #2544: these are the callables a call on a non-function binder falls
    through to, dropping the binding. With neither, there is no fall-through:
    the call reaches the binder (or nothing) and the ordinary checks judge it,
    so the #2544 refusal would be a false statement about a callable that does
    not exist. `_signature_table` puts fns and externs in one table, so the
    extern half needs no second lookup; the built-in constructors are always
    in the case table."""
    return (name in (types.get(FNS_KEY) or {})
            or name in (types.get(CASES_KEY) or {}))


def refuse_call_on_non_function(name: str, local: str, filename: str,
                                line: int) -> None:
    """Issue #2544: a call on a binder whose type is not a function.

    `tag: Str` can never be the callee of `tag("x")`, so that call names the
    same-named module `fn`/`extern`/case instead and the binding is silently
    dropped. This guard is deliberately keyed on the TYPE ENVIRONMENT rather
    than on a list of binder forms: the lowering that establishes a binder
    (`let`, `for`, arrow, match arm, provide-method parameter, effect/approval
    `let`) records its type there, so a typed form added later is covered
    without a second edit.

    It fires only when `names_a_module_callee` finds the module `fn`/extern or
    case the binding would be dropped for. A call on a non-function binder
    with no same-named callable names no fall-through at all, so the refusal
    (whose message is about that module callable) would be false; the ordinary
    checks own that call.

    One binder form has NO type in this environment: the `every … in` item of a
    plain iteration. The guard cannot judge it and leaves it to the lowering's
    `_binder_names` scan instead: a call on it is admitted here, the component
    scan refuses it when a same-named module callable exists, and with none the
    call lowers as a call on the binder's `name` node.

    A component `let <x> = effect <acquire>` used to be the second such form
    because a host acquisition typed to nothing (`Map.new()`). It no longer is:
    lowering records the acquisition's family as the binder's type (a host
    `Map` is `Map[Any, Any]`, the key and value types being the resource's
    own), so the guard judges it here. The item-445 scan still refuses the
    module `fn`/extern pairing first, at its own site; the case fall-through
    the scan does not see is refused here. A call on such a binder with no
    same-named callable names no fall-through and is admitted, as pinned by
    `test_2544_provide_param_shadows_module_fn.py`.

    A local of function type never reaches here (the call is on the value,
    #1823), in either spelling: `is_function_type` covers `(Int) -> Str` and
    `Fn[Int, Int]`. `Any`/`Value` (erased dynamic types), `Never` (the
    uninhabited bottom) and a still-unknown binder (⊥) are left to the
    ordinary checks so an open, uninhabited or untyped callable stays admitted.
    """
    rendered = render_type(local) or local
    raise RevlError(
        filename, line,
        f"`{name}` is bound here as `{rendered}`, which is not a function, "
        f"so it cannot be called",
        hint=f"a call on `{name}` would reach the module callable of that name "
             "and drop this binding; rename the binding, or give it a function "
             "type (`(Int) -> Str`)",
        code="T1", category="type-mismatch",
        expected="a function type", actual=rendered,
    )


def call_function_value(expr, fn_type: str, what: str, arg_types: list,
                        tenv: dict, types: dict,
                        filename: str | None, line: int) -> str | None:
    """Type a call through a value of function type (a `let`-bound arrow, a
    parameter, a record field read into a `let` …)."""
    _, parts = parse_type(fn_type)
    if not parts or parts == [""]:
        # a bare `Fn` (or `Fn[]`) is accepted as a function-typed spelling but
        # names no signature, so a call on it has nothing to be held to. Stay
        # untyped, as before the value path admitted the generic spelling.
        return None
    params, returns = parts[:-1], parts[-1]
    check_function_value_arity(what, fn_type, params, len(expr.args),
                               filename, line)
    _check_arrow_args(expr.args, params, tenv, types, filename, what)
    result = function_value_result(what, params, returns, arg_types, types,
                                   filename, line)
    for i, (p, a, arg) in enumerate(zip(params, arg_types, expr.args)):
        refuse_no_result(arg, a, tenv, types, filename,
                         f"argument {i + 1} of {what}", p)
        refuse_nested_widening(arg, p, a, tenv, types, filename,
                               f"argument {i + 1} of {what}")
    return result


def local_function_call_type(node: dict, tenv: dict, types: dict,
                             services: dict, filename: str | None,
                             line: int) -> str | None:
    """The type of a lowered call on a function value: the `call` on a `name`
    node a component position writes for a parameter or `let`-bound arrow
    (`g(1)` in a provide method), or on an arrow applied in place
    (`((v: Int): Int => v)(n)`, issue #2515), as `infer_ast` types the same
    call through `call_function_value`: the arity and every argument are held
    to the function type, and the result is its return. Both spellings of a
    function type, `(Int) -> Str` and `Fn[Int, Str]`, take this path and are
    checked; admitting the generic spelling must not leave a call unjudged.

    Issue #2490: a provide-method parameter named `Some` is the callee of
    `Some(1)` as it is in a `fn` body, and this arm gives that call the type
    the `fn` body gives it; before it the call typed as nothing. None for any
    other callee, and for a name the type environment does not hold as a
    function type."""
    callee = node.get("callee")
    if not isinstance(callee, dict):
        return None
    if callee.get("kind") == "arrow":
        fn_type = infer_ir(callee, tenv, types, services, filename, line)
        if not is_function_type(fn_type):
            return None
        return _function_value_call_type(IN_PLACE_CALLEE, fn_type, node, tenv,
                                         types, services, filename, line)
    if callee.get("kind") != "name":
        return None
    name = callee.get("id")
    fn_type = tenv.get(name)
    head = parse_type(fn_type)[0]
    if not is_function_type(fn_type):
        # issue #2544, the case-constructor half: a call on a local lowers to
        # this `call`/`name` shape, while a case call lowers to a `var`, so a
        # non-function local here is the same dropped binding the AST guard
        # refuses -- only when the module `fn`/extern or case it would be
        # dropped for exists (the AST guard's `names_a_module_callee`).
        # `Any`/`Value`/`Never` and a still-unknown binder stay admitted too.
        if (filename and fn_type is not None
                and not is_function_type(fn_type)
                and head not in _OPEN_CALLABLE_HEADS
                and names_a_module_callee(name, types)):
            refuse_call_on_non_function(surface_name(name), fn_type, filename,
                                        line)
        return None
    return _function_value_call_type(f"`{surface_name(name)}`", fn_type, node,
                                     tenv, types, services, filename, line)


def _function_value_call_type(what: str, fn_type: str, node: dict, tenv: dict,
                              types: dict, services: dict,
                              filename: str | None, line: int) -> str | None:
    """The result of calling a value of `fn_type` with `node`'s arguments,
    `what` naming the callee in a refusal."""
    _, parts = parse_type(fn_type)
    if not parts or parts == [""]:
        # a bare `Fn`/`Fn[]` spelling has no signature to check the call
        # against; leave it untyped rather than index past an empty list
        return None
    params, returns = parts[:-1], parts[-1]
    args = node.get("args") or []
    check_function_value_arity(what, fn_type, params, len(args), filename, line)
    arg_types = [infer_ir(a, tenv, types, services, filename, line)
                 for a in args]
    result = function_value_result(what, params, returns, arg_types, types,
                                   filename, line)
    for i, (p, a, arg) in enumerate(zip(params, arg_types, args)):
        refuse_no_result_node(arg, a, tenv, types, services, filename, line,
                              f"argument {i + 1} of {what}", p)
    return result


def surface_name(name: str) -> str:
    """The spelling the author wrote for a lowered local `name`: a binding
    that spells a host predeclared name (`Some`, `len`) is escaped by one
    trailing `_` at lowering (`lower._predeclared_mangle`, injective), and a
    message names the local as the `fn` body's checker does, not its escape.
    Any other name is its own spelling."""
    from .lower import _predeclared_mangle
    if name.endswith("_") and _predeclared_mangle(name[:-1]) == name:
        return name[:-1]
    return name


def check_function_value_arity(what: str, fn_type: str, params: list,
                               given: int, filename: str | None,
                               line: int) -> None:
    """Refuse a call through a value of function type that does not supply
    exactly its declared arity. Shared by the AST and IR call arms."""
    if filename and given != len(params):
        rendered = ", ".join(render_type(p) or "_" for p in params) or "no arguments"
        raise RevlError(
            filename, line,
            f"{what} is a `{render_type(fn_type)}` and takes {len(params)} "
            f"argument(s), {given} given",
            hint=f"its parameters are `({rendered})` — revl has no default, "
                 "optional, or variadic parameters, so every call supplies "
                 "exactly the declared arity",
            code="T1", category="type-mismatch",
        )


def function_value_result(what: str, params: list, returns: str,
                          arg_types: list, types: dict,
                          filename: str | None, line: int) -> str | None:
    """Hold each argument to its parameter type and answer the call's type.
    Shared by the AST and IR call arms."""
    if filename:
        for i, (p, a) in enumerate(zip(params, arg_types)):
            if p and a and not compatible(p, a, types):
                raise mismatch(filename, line, f"argument {i + 1} of {what}", p, a,
                               why=unresolved_nominal_reason(p, a, types))
    # Elimination: calling an async-typed value yields the *unwrapped* `T` — the
    # tier-level await is implicit (item 92 §2). No expression ever has type
    # `Async[T]`; admission that this call sits in an async context is lower's
    # job, not the checker's.
    rhead, rargs = parse_type(returns)
    if rhead == "Async":
        return rargs[0] if rargs else None
    if returns == "Any":
        # item 75(a) §3.2/§6: `Any` in a function type's return is the *absence*
        # of a claim — it is how a ⊥ result (an arrow whose body depends on an
        # un-annotated parameter) renders. Handing `Any` back as the call's
        # inferred type would make the ordinary operand checks (`x + f(1)`) and
        # the erased-value checks refuse a call that was silent before this
        # item, which is exactly the migration class §6 rules out. Unknown, not
        # `Any`; arity and the argument positions were already checked above.
        return None
    return returns


def _check_arrow(expr, expected: str, ehead, eargs, tenv: dict, types: dict,
                 filename: str, where: str, line: int) -> None:
    """Check an arrow against an expected type — the checking position that
    takes arrows off the unchecked frontier.

    The expected function type supplies the parameter types the arrow never
    wrote, so the body is checked in an environment where they are known, and
    against the expected *return* type. A parameter the author did annotate
    must still accept what this position will pass it (contravariance), so an
    annotation can only ever be wider than the expectation."""
    refuse_self_declared_async(expr, filename)
    if _is_wildcard(expected):
        infer_ast(expr, tenv, types, filename)
        return
    if ehead not in _FUNCTION_TYPE_HEADS:
        raise RevlError(
            filename, line,
            f"{where} expects `{render_type(expected)}`, got an arrow",
            hint="an arrow is a function value; write the expected type as a "
                 "function type, e.g. `(Int) -> Str` (docs/function-types.md)",
            code="T1", category="type-mismatch",
            expected=render_type(expected), actual="a function value",
        )
    if not eargs:
        # a bare `Fn` names a function type with no signature. The checker
        # accepts the spelling elsewhere, so there is nothing here to hold the
        # arrow to; infer it rather than indexing past an empty argument list.
        infer_ast(expr, tenv, types, filename)
        return
    want_params, want_return = eargs[:-1], eargs[-1]
    if len(expr.params) != len(want_params):
        rendered = ", ".join(render_type(p) or "_" for p in want_params) or "no parameters"
        raise RevlError(
            filename, line,
            f"{where} expects `{render_type(expected)}` — {len(want_params)} "
            f"parameter(s), but this arrow declares {len(expr.params)}",
            hint=f"the expected parameters are `({rendered})`",
            code="T1", category="type-mismatch",
        )
    annotations = arrow_annotations(expr)
    resolved: list = []
    inner = dict(tenv)
    for name, written, want in zip(expr.params, annotations, want_params):
        if written and not compatible(written, want, types):
            raise mismatch(filename, line,
                           f"parameter `{name}` of this arrow (from {where})",
                           want, written)
        resolved.append(written or want)
        bind_local(inner, name, resolved[-1])
    # The body is checked against the *unwrapped* return: the async color is a
    # tier property, not part of the value's shape (item 92 §2). `_resolve_arrow`
    # still writes the async-headed `want_return` back onto the node, so the
    # color reaches the IR through the existing pipe.
    body_return = want_return
    rhead, rargs = parse_type(want_return)
    if rhead == "Async":
        body_return = rargs[0] if rargs else None
    # item 75(a) §3.1: a written return annotation is checked against what the
    # position asks for (covariantly), and against the *unwrapped* return when
    # the position is async — rule C3, an annotation on an arrow that will be
    # coerced into an `Async[T]` slot names the sync inner type `T`.
    written_return = getattr(expr, "written_returns", None)
    if written_return and body_return and not compatible(body_return, written_return, types):
        raise mismatch(filename, line,
                       f"the return type of this arrow (from {where})",
                       body_return, written_return)
    check_ast(expr.body, body_return, inner, types, filename,
              f"the body of this arrow (from {where})")
    # The *position's* return reaches the node, not the annotation's: it is the
    # one that can carry an async colour, and rule C1 has already refused a
    # written `Async[...]`, so this is where colour comes from and the only
    # place it can. Where the position says nothing more than the annotation
    # does, the annotation is the more precise of the two.
    _resolve_arrow(expr, resolved,
                   written_return if (written_return and rhead != "Async"
                                      and _is_wildcard(want_return))
                   else want_return)


def _check_generic_case(expr, ehead: str | None, eargs: list[str], tenv: dict,
                        types: dict, filename: str) -> bool:
    """Check a generic variant case call against an instantiation of its ADT.

    `Jj(e)` where `Mb[Int]` is expected checks `e` against `Int`, the declared
    payload with the expectation's arguments substituted, so a wrong payload is
    reported as `Jj(...)` payload expects `Int` and a nested `Jj(Jj(1))` meets
    `Mb[Mb[Int]]` from the outside in (issue #2402). False when the call is not
    such a case, or the expectation names another type; the caller then infers
    and compares as before."""
    from .parser import ExprVar
    callee = expr.callee
    if not isinstance(callee, ExprVar) \
            or is_function_type(tenv.get(callee.name)):
        return False
    case = (types.get(CASES_KEY) or {}).get(callee.name)
    params = generic_variant_params(case and case["adt"], types)
    if not params or case["adt"] != ehead or len(eargs) != len(params):
        return False
    payload = substitute(case.get("payload"), dict(zip(params, eargs)))
    for i, arg in enumerate(expr.args):
        if i == 0 and payload:
            check_ast(arg, payload, tenv, types, filename,
                      f"`{callee.name}(...)` payload")
        else:
            infer_ast(arg, tenv, types, filename)
    return True


def check_ast(expr, expected: str | None, tenv: dict, types: dict,
              filename: str, where: str) -> None:
    """Bidirectional check of a parser-AST expression against `expected`."""
    from .parser import ExprArrow, ExprBlockArm, ExprCall, ExprIf, ExprList, \
        ExprMatch, ExprRecord, ExprRecordUpdate

    line = getattr(expr, "line", 0)
    # a hole in check position takes the expectation as its type and is done:
    # it has no sub-expressions to check, and it satisfies whatever is asked
    # of it by construction (docs/holes.md)
    if pin_hole(expr, expected, filename, where):
        return
    if expected is None:
        infer_ast(expr, tenv, types, filename)
        return
    # a case call in check position meets the arity rule before any
    # expectation-directed path can skip `infer_ast` (issue #2447)
    check_case_call_arity(expr, tenv, types, filename)
    spec = types.get(expected or "")
    if isinstance(expr, ExprRecord) and spec is not None and spec.get("kind") == "record":
        declared = spec.get("fields", {})
        given = {name for name, _ in expr.fields}
        missing = sorted(set(declared) - given)
        extra = sorted(given - set(declared))
        if missing or extra:
            parts = []
            if missing:
                parts.append(f"missing {', '.join(f'`{m}`' for m in missing)}")
            if extra:
                parts.append(f"unknown {', '.join(f'`{e}`' for e in extra)}")
            raise RevlError(filename, line,
                            f"record literal for `{expected}` has {'; '.join(parts)}",
                            repair=record_repair(filename, line, expected,
                                                 missing, extra))
        for name, value in expr.fields:
            check_ast(value, declared.get(name), tenv, types, filename,
                      f"field `{name}` of `{expected}`")
        return
    ehead, eargs = parse_type(expected)
    if isinstance(expr, ExprArrow):
        _check_arrow(expr, expected, ehead, eargs, tenv, types, filename, where, line)
        return
    if isinstance(expr, ExprList) and ehead == "List":
        for item in expr.items:
            check_ast(item, eargs[0], tenv, types, filename, f"element of `{expected}`")
        return
    if isinstance(expr, ExprCall) and _check_generic_case(
            expr, ehead, eargs, tenv, types, filename):
        return
    if isinstance(expr, ExprIf):
        refuse_no_result(expr.cond, infer_ast(expr.cond, tenv, types, filename),
                         tenv, types, filename, TERNARY_COND_WHERE)
        check_ast(expr.then, expected, tenv, types, filename, where)
        check_ast(expr.otherwise, expected, tenv, types, filename, where)
        return
    if isinstance(expr, ExprMatch):
        # Each arm body is checked against the expectation individually, with
        # the arm's payload binding in scope. Inferring the *joined* arm type
        # and checking that once misses disagreeing arms: when arms conflict
        # the join is None (unknown), so a single `compatible` check silently
        # passes. Per-arm check-position closes that hole while staying silent
        # where an arm's type is genuinely unknown.
        scrutinee_t = infer_ast(expr.scrutinee, tenv, types, filename)
        refuse_no_result(expr.scrutinee, scrutinee_t, tenv, types, filename,
                         SCRUTINEE_WHERE)
        spec = _scrutinee_spec(types, scrutinee_t)
        # Index the variant's case table once (name -> payload) instead of
        # rescanning `spec["cases"]` for every arm — O(arms + cases), not
        # O(arms x cases); last-write-wins on a duplicate name, as before.
        cases_by_name = (
            {case["name"]: case["payload"] for case in spec.get("cases", [])}
            if spec is not None and spec.get("kind") == "variant" else None)
        for pattern, bind, body in expr.arms:
            inner = dict(tenv)
            if bind is not None:
                bind_local(inner, bind,
                           match_arm_payload(cases_by_name, scrutinee_t, pattern))
            check_ast(body, expected, inner, types, filename, where)
        return
    if isinstance(expr, ExprRecordUpdate):
        # docs/records.md §3: the result is `base`'s type, so the expectation
        # is checked against that; the field updates are checked per-field.
        base_t = infer_ast(expr.base, tenv, types, filename)
        struct = structural_fields(base_t)
        spec = types.get(base_t or "")
        if struct is not None:
            declared = struct  # anonymous base: field-check against its shape (item 71)
        elif spec is not None and spec.get("kind") == "record":
            declared = spec.get("fields", {})
        else:
            declared = None
        if declared is not None:
            for name, value in expr.updates:
                if struct is not None and name not in declared:
                    raise RevlError(
                        filename, line,
                        f"record update names `{name}`, which is not a field of "
                        f"`{render_type(base_t)}`",
                        hint=fields_hint(declared),
                    )
                check_ast(value, declared.get(name), tenv, types, filename,
                          f"update of field `{name}` of `{render_type(base_t)}`")
        if base_t and not compatible(expected, base_t, types):
            raise mismatch(filename, line, where, expected,
                           render_type(base_t) or base_t)
        return
    if isinstance(expr, ExprBlockArm):
        # A `let`/`var` in the arm block extends the arm's scope for the tail;
        # the imperative statements (`while`, `if`, assignments) add no
        # tail-visible name and are validated in full at lowering, where the
        # ordinary fn-body machinery runs. The tail is checked against the
        # expectation like any other arm body.
        inner = dict(tenv)
        for stmt in expr.stmts:
            _extend_arm_tenv(stmt, inner, types, filename)
        check_ast(expr.tail, expected, inner, types, filename, where)
        return
    actual = infer_ast(expr, tenv, types, filename)
    struct = structural_fields(actual)
    if struct is not None and spec is not None and spec.get("kind") == "record":
        # An anonymous record literal flowing into a declared nominal record is
        # the boundary where the structural type unifies with the nominal
        # (item 71): the field set must match and each field type must be
        # compatible (the `List[Never]` bottom rule is the per-field recursion).
        declared = spec.get("fields", {})
        missing = sorted(set(declared) - set(struct))
        extra = sorted(set(struct) - set(declared))
        if missing or extra:
            parts = []
            if missing:
                parts.append(f"missing {', '.join(f'`{m}`' for m in missing)}")
            if extra:
                parts.append(f"unknown {', '.join(f'`{e}`' for e in extra)}")
            raise RevlError(filename, line,
                            f"{where} expects `{expected}`, but the record has "
                            f"{'; '.join(parts)}")
        for name, ftype in struct.items():
            if ftype and not compatible(declared.get(name), ftype, types):
                raise mismatch(filename, line,
                               f"field `{name}` of `{expected}`",
                               declared.get(name), ftype)
        return
    if actual and not compatible(expected, actual, types):
        raise mismatch(filename, line, where, expected, actual,
                       why=unresolved_nominal_reason(expected, actual, types),
                       extra_hint=_int_division_hint(expr, expected, actual,
                                                     tenv, types))
    refuse_no_result(expr, actual, tenv, types, filename, where, expected)
    refuse_nested_widening(expr, expected, actual, tenv, types, filename, where)


def _int_division_hint(expr, expected: str | None, actual: str | None,
                       tenv: dict, types: dict) -> str | None:
    """Issue #3496: `/` on two `Int` operands is a `Float` (docs/arithmetic.md),
    so a position expecting `Int` refuses it — and the refusal used to stop
    there, leaving the author to discover `div_floor` by reading the stdlib.
    When the mismatching expression is exactly that division, the refusal names
    the integer-quotient forms."""
    from .parser import ExprBin
    if parse_type(expected)[0] != "Int" or parse_type(actual)[0] != "Float":
        return None
    if not isinstance(expr, ExprBin) or expr.op != "/":
        return None
    lt = infer_ast(expr.left, tenv, types, None)
    rt = infer_ast(expr.right, tenv, types, None)
    if lt and rt and parse_type(lt)[0] == "Int" and parse_type(rt)[0] == "Int":
        return ("`/` on two `Int`s gives a `Float`; the integer quotient is "
                "`a.div_floor(b)` (also `div_trunc`, `div_euclid`) "
                "(docs/arithmetic.md)")
    return None


# ------------------------------------------------------- IR inference (components)

# Issue #3457: the component-stratum operator arms of
# `lower._lower_component_pure_expr` ask `infer_ir` for each operand's type
# after lowering it, and each answer walked the operand's subtree, so a chain
# of n operators in a provide method cost about n*n/2 inferences. Inside
# `infer_ir_memo()` a non-raising inference is kept for the pass. Unlike
# `infer_ast`'s memo the type environment is keyed by CONTENT, not identity:
# the component lowering binds and unbinds names in `env.type_env` in place
# (match-arm payloads, arrow parameters, setup `let`s), and a content key
# cannot return an answer computed under different bindings. The node, the
# type table and the service table are keyed by identity (held by the entry so
# no id is reused while it lives); `infer_ir` reads none of the keys the
# lowering adds to a node after inferring it (`operands`, `widen`). A raising
# inference (`filename` given) is never memoised, and neither is one whose
# environment holds an unhashable value.
_INFER_IR_MEMO: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "revl_infer_ir_memo", default=None)


@contextlib.contextmanager
def infer_ir_memo():
    """Keep non-raising `infer_ir` answers for the duration of the block.

    Re-entrant: a nested scope shares the outermost one's memo. The caller
    owns the soundness condition: neither the type table nor the service table
    is mutated inside the block, and no IR node is changed in a key `infer_ir`
    reads after it was inferred."""
    if _INFER_IR_MEMO.get() is not None:
        yield
        return
    token = _INFER_IR_MEMO.set({})
    try:
        yield
    finally:
        _INFER_IR_MEMO.reset(token)


def infer_ir_memo_active() -> bool:
    return _INFER_IR_MEMO.get() is not None


def infer_ir(node, tenv: dict, types: dict, services: dict,
             filename: str | None = None, line: int = 0) -> str | None:
    """Best-effort type of a lowered component-body IR node; see
    `_infer_ir`. Memoised inside `infer_ir_memo()` (issue #3457)."""
    memo = _INFER_IR_MEMO.get()
    if memo is None or filename is not None or not isinstance(node, dict):
        result = _infer_ir(node, tenv, types, services, filename, line)
        if filename and isinstance(node, dict):
            _refuse_no_operand_node(node, result, tenv, types, services,
                                    filename, line)
        return result
    try:
        key = (id(node), id(types), id(services), tuple(tenv.items()))
        hit = memo.get(key)
    except TypeError:  # an unhashable value in the environment
        return _infer_ir(node, tenv, types, services, filename, line)
    if hit is not None and hit[0] is node and hit[1] is types \
            and hit[2] is services:
        return hit[3]
    result = _infer_ir(node, tenv, types, services, filename, line)
    memo[key] = (node, types, services, result)
    return result


def _infer_ir(node, tenv: dict, types: dict, services: dict,
              filename: str | None = None, line: int = 0) -> str | None:
    """Best-effort type of a lowered component-body IR node. `services` maps
    service name -> ServiceDecl; `tenv` maps *safe* names -> types.

    With `filename`, definite operator/builtin mismatches raise (the component
    effect-setup op sweep — HOLE 2 / HOLE 3(c)); without it, it is a pure type
    oracle that never raises. Unknown/host-valued operands infer to `None` and
    are left alone in both modes, so the sweep stays silent where unknown."""
    if not isinstance(node, dict):
        return None
    kind = node.get("kind")
    if kind == "lit":
        v = node.get("value")
        if isinstance(v, bool):
            return "Bool"
        if isinstance(v, int):
            # the same bound the parser-AST checker enforces; IR literals come
            # from already-checked source, so this is the belt to its braces
            _reject_int_literal_range(filename, line, v)
            return "Int"
        if isinstance(v, float):
            _reject_float_literal_range(filename, line, v)
            return "Float"
        if isinstance(v, str):
            return "Str"
        return None
    if kind == "decode" and "schema" in node:
        # issue #3611: the `infer_ast` ExprDecode/ExprEncode twins
        infer_ir(node.get("value"), tenv, types, services, filename, line)
        return f"Result[{node.get('type')}, {DECODE_ERROR_TYPE}]"
    if kind == "encode" and "type" in node:
        infer_ir(node.get("value"), tenv, types, services, filename, line)
        return "Any"
    if kind in ("format", "interp"):
        # the interpolated operands are checked like any other expression
        # (issue #2478), the `infer_ast` Interp twin; the template is a Str
        if kind == "format":
            operands = node.get("args") or []
        else:
            operands = [p[1] for p in node.get("parts") or []
                        if isinstance(p, (list, tuple)) and len(p) == 2
                        and p[0] == "expr"]
        for operand in operands:
            t = infer_ir(operand, tenv, types, services, filename, line)
            refuse_no_result_node(operand, t, tenv, types, services, filename,
                                  line, "`${...}`")
        return "Str"
    if kind == "hole":
        # a lowered hole always carries the type it was admitted with
        return node.get("type")
    if kind == "name":
        return tenv.get(node.get("id"))
    if kind == "var":
        return tenv.get(node.get("name"))
    if kind == "config":
        return tenv.get(f"config.{node.get('field')}")
    if kind == "spawn":
        # a spawn expression yields an instance handle; the type names the
        # component instantiated (docs/design-v2-instances.md). It is a
        # host-frontier value — its one operation, `.dispose()`, is the
        # acquisition's inverse — so the type is advisory, like any acquired
        # value's, and is never structurally compared.
        return f"Instance[{node.get('component')}]"
    if kind == "instance-get":
        # a provision read off a spawn handle (`s.<key>`) yields the service
        # the target component declares at that key (docs/design-v2-instances.md).
        # It is a host-frontier value — resolved through the handle's own local
        # realm at runtime — so the type is advisory, like a spawn handle's own,
        # and is never structurally compared. The key was validated to be a
        # provision at lower time, so `service` is always present.
        return node.get("service")
    if kind == "call":
        callee = node.get("callee")
        if filename and isinstance(callee, dict) and callee.get("kind") == "var":
            # `Some`/`None` (and an untagged `Ok`/`Err`) lower to a call of
            # the constructor, not an `adt` node: count its arguments too
            # (issue #2447)
            case = (types.get(CASES_KEY) or {}).get(callee.get("name"))
            if case is not None and str(case.get("adt") or "").startswith(
                    ("Opt[", "Result[")):
                check_case_arity(callee["name"], case,
                                 len(node.get("args") or []), filename, line)
        builtin_case = builtin_case_call_type(node, tenv, types, services,
                                              filename, line)
        if builtin_case is not None:
            return builtin_case
        local_call = local_function_call_type(node, tenv, types, services,
                                              filename, line)
        if local_call is not None:
            return local_call
        target = node.get("target")
        # issue #3342: a `get` off the host Map a `handoff` declaration types
        # (lower._bind_handoff_map writes its value type under this key) is
        # `Opt[V]`; every other host verb result stays opaque.
        if isinstance(target, dict) and target.get("kind") == "name" \
                and node.get("method") == "get":
            handoff_value = tenv.get(f"handoff_map.{target.get('id')}")
            if handoff_value is not None:
                return f"Opt[{handoff_value}]"
        if isinstance(target, dict) and target.get("kind") == "req":
            svc = services.get(tenv.get(f"req.{target.get('name')}") or "")
            if svc is not None:
                decl = svc.methods.get(node.get("method"))
                if decl is not None:
                    return decl.returns
        return None
    if kind == "fn":
        name = node.get("name")
        # issue #2544, the provide-method half: a `fn` node names the module
        # callable, but if the type environment holds a binder of that name
        # that is NOT a function, the call was the same silent fall-through
        # `infer_ast` above refuses -- again only when a `fn`/extern of that
        # name exists, the callable this node would have named. A
        # function-typed binder is the #1823 carve-out and stays admitted in
        # either spelling; an open (`Any`/`Value`), uninhabited (`Never`) or
        # unknown (⊥) binder stays lenient.
        local = tenv.get(name)
        head = parse_type(local)[0]
        if (filename and local is not None and not is_function_type(local)
                and head not in _OPEN_CALLABLE_HEADS
                and names_a_module_callee(name, types)):
            refuse_call_on_non_function(name, local, filename, line)
        sig = (types.get(FNS_KEY) or {}).get(name)
        if sig is None:
            return None
        args = node.get("args") or []
        if filename and len(args) != len(sig["params"]):
            rendered = ", ".join(render_type(p) or "_"
                                 for p in sig["params"]) or "no arguments"
            raise RevlError(
                filename, line,
                f"`{name}` takes {len(sig['params'])} argument(s), {len(args)} given",
                hint=f"`{name}` is declared `({rendered})` — revl has no default, "
                     "optional, or variadic parameters, so every call supplies "
                     "exactly the declared arity",
                code="T1", category="type-mismatch",
            )
        subst: dict = {}
        for i, (p, a) in enumerate(zip(sig["params"], args)):
            at = infer_ir(a, tenv, types, services, filename, line)
            if unify(p, at, subst, types):
                if not (_mentions_unit(at) and _carries(p, sig["returns"])):
                    refuse_no_result_node(a, at, tenv, types, services, filename,
                                          line, f"argument {i + 1} of `{name}(...)`", p)
                continue
            if filename:
                raise mismatch(filename, line, f"argument {i + 1} of `{name}(...)`",
                               substitute(p, subst), at,
                               why=unresolved_nominal_reason(
                                   substitute(p, subst), at, types))
            return None
        return substitute(call_returns(sig), subst)
    if kind == "builtin":
        target_t = infer_ir(node.get("target"), tenv, types, services, filename, line)
        args = [infer_ir(a, tenv, types, services, filename, line) for a in node.get("args") or []]
        refuse_mixed_list_node(node.get("target"), tenv, types, services,
                               filename, line)
        refuse_no_result_node(node.get("target"), target_t, tenv, types, services,
                              filename, line,
                              f"the receiver of `{node.get('method')}`")
        result = builtin_check(node.get("method"), target_t, args, filename, line,
                               types)
        for arg, a in zip(node.get("args") or [], args):
            refuse_no_result_node(arg, a, tenv, types, services, filename, line,
                                  f"builtin `{node.get('method')}` argument", target_t)
        return result
    if kind == "maplit":
        # `Map.empty()` (docs/stdlib-2.0.md §Map): bottom-typed empty value.
        return "Map[Str, Never]"
    if kind == "list":
        # a list literal is pinned by its elements (mirrors `infer_ast`'s
        # ExprList), so `[1, 2].length()` types as `List[Int]`, not None
        item = None
        for e in node.get("items") or []:
            t = infer_ir(e, tenv, types, services, filename, line)
            item = t if item is None else join(item, t, types)
        return f"List[{item}]" if item else "List[Never]"
    if kind == "record":
        # item 405: an anonymous record literal infers a STRUCTURAL record type
        # from its fields (mirrors `infer_ast`'s `ExprRecord`, item 71). Without
        # this, the lowered path left an anonymous binding untyped (None), so a
        # later `a.missing` read on it was never field-checked inside a provide
        # method — the residual of the 404 coverage class. Naming the structural
        # type here is what lets the `field` case above refuse the bad read; at a
        # declared boundary the structural type still meets the nominal record
        # field-wise (`compatible`), so a valid record-literal return stays clean.
        shape: dict[str, str | None] = {}
        for name, value in node.get("fields") or []:
            shape[name] = infer_ir(value, tenv, types, services, filename, line)
        return format_structural(shape)
    if kind == "record_update":
        # F4: `infer_ir` had NO case for a record update, so stratum 3 accepted
        # `{ r | nope = 1 }` and `{ r | id = "not an int" }` that a `fn` body
        # (stratum 1, `infer_ast`'s `ExprRecordUpdate`) refuses by name and by
        # type. Mirror the same three docs/records.md §3 rules — the field must
        # exist, its replacement must match, the result is the base's type — on
        # the lowered dialect. The base's shape is resolved either structurally
        # (an anonymous literal, item 71) or nominally through `types`.
        base_t = infer_ir(node.get("base"), tenv, types, services, filename, line)
        struct = structural_fields(base_t)
        declared = struct if struct is not None \
            else nominal_record_fields(base_t, types)
        for name, value in node.get("updates") or []:
            vt = infer_ir(value, tenv, types, services, filename, line)
            if declared is None:
                # a host-frontier or otherwise unrecoverable base: stay silent,
                # exactly as `infer_ast` does when the base type is unknown
                continue
            if filename and name not in declared:
                raise RevlError(
                    filename, line,
                    f"record update names `{name}`, which is not a field of "
                    f"`{render_type(base_t)}`",
                    hint=fields_hint(declared),
                )
            ftype = declared.get(name)
            if filename and vt and ftype and not compatible(ftype, vt, types):
                raise mismatch(filename, line, f"update of field `{name}`",
                               ftype, vt,
                               why=unresolved_nominal_reason(ftype, vt, types))
        return base_t
    if kind == "adt":
        # F4: ADT-case construction had no `infer_ir` case, so a provide body
        # accepted `P("str")` where `type P = P(Int)` — refused in a `fn` body
        # by `infer_ast`'s case-table payload check. Same diagnostic here.
        tname = node.get("type")
        case_name = node.get("case")
        args = node.get("args") or []
        case_entry = (types.get(CASES_KEY) or {}).get(case_name)
        if filename and case_entry is not None:
            # issue #2447: the payload count, as `infer_ast` checks it
            check_case_arity(case_name, case_entry, len(args), filename, line)
        spec = types.get(tname or "")
        generic = isinstance(spec, dict) and bool(spec.get("params"))
        payload = None
        if isinstance(spec, dict) and spec.get("kind") == "variant" and not generic:
            for case in spec.get("cases") or []:
                if case.get("name") == case_name:
                    payload = case.get("payload")
                    break
        first = None
        for i, arg in enumerate(args):
            at = infer_ir(arg, tenv, types, services, filename, line)
            if i == 0:
                first = at
            if i == 0 and filename and payload and at \
                    and not compatible(payload, at, types):
                raise mismatch(filename, line, f"`{case_name}(...)` payload",
                               payload, at,
                               why=unresolved_nominal_reason(payload, at, types))
            if i == 0 and payload:
                refuse_no_result_node(arg, at, tenv, types, services, filename,
                                      line, f"`{case_name}(...)` payload", payload)
        if case_name in ("Ok", "Err") and case_entry is not None and str(
                case_entry.get("adt") or "").startswith("Result["):
            # issue #2483: the built-in `Ok`/`Err` lower to an `adt` node of
            # `Result[Any, Any]`; type the known side as `infer_ast` does
            return builtin_case_result(case_name, first)
        # A GENERIC ADT's construction names the bare head (`Box`), not the
        # instantiation (`Box[Int]`) — the case table carries the declaration's
        # own spelling. Reporting the bare head would make an honest
        # `-> Box[Int] = B(1)` a head-arity mismatch, so a generic ADT stays
        # unknown here (stratum 1 has its own separate gap on the same shape,
        # filed; this is not the place to invent an answer it does not give).
        return None if generic else tname
    if kind == "match":
        # F4: `infer_ir` had no `match` case, so every arm body escaped the
        # raising sweep and the eliminator's own type was unknown. Each arm is
        # inferred with its payload binding in scope (the lowering writes the
        # bound name and `payload_type` onto the arm) and the arm types join,
        # mirroring `infer_ast`'s `ExprMatch`.
        result = None
        first = True
        for arm in node.get("arms") or []:
            inner = dict(tenv)
            bind = arm.get("bind")
            if bind is not None:
                payload_type = arm.get("payload_type")
                if payload_type is not None:
                    inner[bind] = payload_type
                else:
                    inner.pop(bind, None)
            t = infer_ir(arm.get("body"), inner, types, services, filename, line)
            result, first = (t if first else join(result, t, types)), False
        return result
    if kind == "arrow":
        # An arrow whose signature the lowering proved complete carries it in
        # the IR (`param_types` + `returns`); that is exactly the case where a
        # function type is known, so name it. Any other arrow keeps both keys
        # absent, and the component lowering records the type `infer_ast`
        # gives it beside the node instead (`arrow_type_key`, issue #2579).
        param_types = node.get("param_types")
        returns = node.get("returns")
        if param_types is not None and returns:
            return format_type(FN_HEAD,
                               [p or "Any" for p in param_types] + [returns])
        return tenv.get(arrow_type_key(node))

    if kind == "bin":
        lt = infer_ir(node.get("left"), tenv, types, services, filename, line)
        rt = infer_ir(node.get("right"), tenv, types, services, filename, line)
        if node.get("op") == "??":
            refuse_no_result_node(node.get("right"), rt, tenv, types, services,
                                  filename, line, "the fallback of `??`",
                                  (parse_type(lt)[1] or [None])[0])
        return _binop_type(node.get("op"), lt, rt, filename, line, types)
    if kind == "un":
        # item 404: bring the lowered-node unary checks to parity with
        # `infer_ast`'s `ExprUn` (stratum 1). Before this, `!` returned `Bool`
        # unconditionally and `~`/`-` returned the operand type unchecked, so a
        # provide-method (stratum 3) accepted `~n` on a non-`Int32` or `-s` on a
        # non-numeric that a `fn`/`test` body refuses — the item-392 class.
        op = node.get("op")
        t = infer_ir(node.get("operand"), tenv, types, services, filename, line)
        if op == "!":
            if filename and t and t != "Bool":
                raise mismatch(filename, line, "operand of `!`", "Bool", t)
            return "Bool"
        if op == "~":
            # Bitwise complement is Int32-only (item 366), matching the binary
            # bitwise operators; it does not trap. `~x == -x - 1` in 32-bit range.
            if filename and t and parse_type(t)[0] != "Int32":
                is_int = parse_type(t)[0] == "Int"
                raise RevlError(
                    filename, line,
                    f"`~` requires an `Int32` operand, got `{render_type(t)}`",
                    hint=("bitwise `~` is Int32-only — narrow with `.to_int32()` "
                          "(docs/arithmetic.md)") if is_int else
                         "bitwise `~` is Int32-only (docs/arithmetic.md)",
                    code="T1", category="type-mismatch")
            return "Int32"
        if filename and t and t not in _NUMERIC:
            raise mismatch(filename, line, "operand of unary `-`", "Int", t)
        return t
    if kind == "len":
        return "Int"
    if kind == "field":
        target = infer_ir(node.get("target"), tenv, types, services, filename, line)
        thead, targs = parse_type(target)
        name = node.get("name")
        if filename and thead == "Opt":
            raise opt_escape_error(filename, line,
                                   f"field access `.{name}`", target,
                                   targs[0] if targs else None,
                                   alt=f"?.{name}")
        # `.length` on a sized value is Int, as `infer_ast` types it. Without
        # this the provide-method stratum answered None, so `xs.length + 1`
        # carried no `operands` and rendered the host operator, where the same
        # sum in a `fn` traps (and where selfhost/lower.rvl annotates it).
        if name == "length" and thead in _SIZED_HEADS:
            return "Int"
        # item 392: the provide-method twin of the item 380(2) refusal in
        # `infer_ast`. A field read off a value whose static type is
        # `Any`/`Value` (the erased-dynamic types — a `json_parse` result) is
        # the 279/299 silent-divergence class: py raises `KeyError` on an absent
        # key, ts yields `undefined`, and neither is a defensible total answer.
        # `infer_ast` (stratum 1 — fn/test/module-fn bodies) already refuses it;
        # component-body typing runs through this lowered path (stratum 3), which
        # bypassed the check, so the SAME expression compiled clean inside a
        # `provide` method body — the same context-scoping gap as the earlier
        # `.length`-in-provide-method bug. Apply the identical refusal here so the
        # divergence is a compile error on every tier, wherever the read sits.
        if filename and thead in ("Any", "Value"):
            raise RevlError(
                filename, line,
                f"field read `.{name}` on a value of type "
                f"`{render_type(target)}` — an erased value has no known fields",
                hint=("bind it to a record type first "
                      f"(`let e: SomeRecord = …; e.{name}` — an `Opt[T]` "
                      "field then reads back the empty Opt on absence), or walk "
                      "it with stdlib/value.rvl (`value_is_object(v)`, "
                      f"`value_opt(v, \"{name}\")`, `value_field_or`)"),
                code="T1", category="type-mismatch")
        # item 405: a read through an anonymous / structural record binding is
        # field-checked in a `fn`/`test` body (`infer_ast`, item 71); apply the
        # same refusal here so a provide-method body (stratum 3) no longer
        # accepts `a.missing` on a `{h: Str}` binding. Mirrors `infer_ast`.
        struct = structural_fields(target)
        if struct is not None:
            if filename and name not in struct:
                raise RevlError(filename, line,
                                f"`{render_type(target)}` has no field `{name}` "
                                f"(fields: {', '.join(sorted(struct)) or 'none'})")
            return struct.get(name)
        spec = types.get(target or "")
        if spec is not None and spec.get("kind") == "record":
            fields = spec.get("fields", {})
            # item 404: a read of a field a known record does not declare is
            # refused in a `fn`/`test` body (`infer_ast`); apply the same
            # refusal here so a provide-method body (stratum 3) no longer
            # accepts `p.missing` on a record `p`.
            if filename and name not in fields:
                raise RevlError(filename, line,
                                f"`{render_type(target)}` has no field `{name}` "
                                f"(fields: {', '.join(sorted(fields)) or 'none'})")
            return fields.get(name)
        return None
    if kind in ("optfield", "optcall"):
        # item 405: the provide-method (stratum 3) twin of `infer_ast`'s
        # `ExprOptField`/`ExprOptCall`. `a?.b` short-circuits on absence, so it
        # REQUIRES an optional on the left and always yields an optional on the
        # right; on a non-optional it is dead syntax the strict tiers cannot
        # render (Rust/Java have no `?.` on a plain value). `infer_ir` had no
        # node case, so `?.` on a non-`Opt` inferred to None and the refusal
        # never fired inside a provide method — the item-392/404 coverage gap.
        # Apply `infer_ast`'s refusals (same diagnostics) here.
        target = infer_ir(node.get("target"), tenv, types, services, filename, line)
        thead, targs = parse_type(target)
        member = node.get("name") if kind == "optfield" else node.get("method")
        if filename and target and not _is_wildcard(target) and thead != "Opt":
            raise RevlError(
                filename, line,
                f"`?.` needs an optional on the left, got `{render_type(target)}`",
                hint=f"`{render_type(target)}` is always present, so the short-circuit is "
                     f"dead — write `.{member}` (syntax-2.0 §2)",
                code="T1", category="type-mismatch",
            )
        if thead != "Opt":
            return None
        inner = targs[0] if targs else None
        if kind == "optcall":
            args = [infer_ir(a, tenv, types, services, filename, line)
                    for a in node.get("args") or []]
            result = builtin_check(node.get("method"), inner, args, filename,
                                   line, types)
        else:
            spec = types.get(inner or "")
            ihead, _ = parse_type(inner)
            if inner == "Opt" or ihead == "Opt":
                result = None
            elif member == "length" and ihead in _SIZED_HEADS:
                result = "Int"
            elif spec is not None and spec.get("kind") == "record":
                fields = spec.get("fields", {})
                if filename and member not in fields:
                    raise RevlError(filename, line,
                                    f"`{render_type(inner)}` has no field `{member}` "
                                    f"(fields: {', '.join(sorted(fields)) or 'none'})")
                result = fields.get(member)
            else:
                result = None
        if result is None:
            return None
        # already-optional inner results are not double-wrapped
        return result if parse_type(result)[0] == "Opt" else f"Opt[{result}]"
    if kind == "index":
        target = infer_ir(node.get("target"), tenv, types, services, filename, line)
        it = infer_ir(node.get("index"), tenv, types, services, filename, line)
        refuse_no_result_node(node.get("target"), target, tenv, types, services,
                              filename, line, "index `[...]`")
        refuse_mixed_list_node(node.get("target"), tenv, types, services,
                               filename, line)
        thead, targs = parse_type(target)
        if filename and thead == "Opt":
            raise opt_escape_error(filename, line, "index `[...]`", target,
                                   targs[0] if targs else None)
        if filename and thead == "Str":
            raise RevlError(
                filename, line,
                "`Str` has no index operator — `[...]` indexes a `List` only",
                hint="use `s.charAt(i)` for the character (or `s.slice(i, j)` "
                     "for a substring, `s.charCodeAt(i)` for the code point) "
                     "— docs/stdlib-2.0.md",
                code="T1", category="type-mismatch",
            )
        # item 404: a non-`Int` index is refused in a `fn`/`test` body
        # (`infer_ast`); apply the same refusal here so a provide-method body
        # (stratum 3) no longer accepts `xs[s]` where a bare `fn` refuses it.
        if filename and it and thead in ("List", "Str") and it != "Int":
            raise mismatch(filename, line, "index", "Int", it)
        if thead == "List":
            return targs[0] if targs else None
        if thead == "Map":
            # issue #2949: a subscript on a `Map[K, V]` yields `V`, so the
            # equality site can mark `m["a"] == 3` for the mixed-width
            # widening exactly as it already does for a `List` element. The
            # lowered node's own `value_type` (set by `_map_key_value_types`)
            # answers first: it is the declared value type even when the target
            # type is no longer recoverable here.
            return node.get("value_type") or (targs[1] if len(targs) > 1 else None)
        if thead == "Str":
            return "Str"
        return None
    if kind == "if":
        return join(infer_ir(node.get("then"), tenv, types, services, filename, line),
                    infer_ir(node.get("else"), tenv, types, services, filename, line),
                    types)
    if kind == "do":
        # A statement-block `match` arm in a component body lowers to a `do`
        # node (lower.py `_lower_component_block_arm`): `let` steps, then a
        # tail whose value is the arm's. Untyped, a `match` with a block arm
        # had no type at all, so a service reached through the arm's value was
        # not a service to the receiver resolvers, and a crossing on it was
        # admitted unmarked and past the approval floor (issue #1729). The
        # tail is read with the arm's own `let`s in scope, under the safe
        # names the lowering gave them.
        inner = dict(tenv)
        for st in node.get("stmts") or []:
            t = infer_ir(st.get("value"), inner, types, services, filename, line)
            if t is not None:
                inner[st.get("name")] = t
            else:
                inner.pop(st.get("name"), None)
        return infer_ir(node.get("tail"), inner, types, services, filename, line)
    return None


def check_ir(node, expected: str | None, tenv: dict, types: dict,
             services: dict, filename: str, line: int, where: str) -> None:
    """Bidirectional check of a lowered IR expression against `expected`.

    F4: stratum 1 (`fn`/`test`) has `check_ast`; stratum 3 (component and
    `provide` method bodies) had only `compatible(declared, infer_ir(...))` —
    inference, never a check position. So the shapes whose refusal lives in
    CHECK position (a record literal against a declared record's field set)
    were admitted inside a `provide` body while the identical `fn` body refused
    them, breaking the item 392/404/405 parity contract at a declared service
    boundary. This is `check_ast`'s structure over the IR dialect: the same
    positions push the expectation inward, and the tail is the same
    structural-meets-nominal resolution followed by `compatible`."""
    if expected is None or not isinstance(node, dict):
        infer_ir(node, tenv, types, services, filename, line)
        return
    kind = node.get("kind")
    if kind == "hole":
        # a lowered hole was already pinned with the type it was admitted at
        return
    spec = types.get(expected or "")
    if kind == "record" and isinstance(spec, dict) and spec.get("kind") == "record":
        declared = spec.get("fields", {})
        given = {name for name, _ in node.get("fields") or []}
        missing = sorted(set(declared) - given)
        extra = sorted(given - set(declared))
        if missing or extra:
            parts = []
            if missing:
                parts.append(f"missing {', '.join(f'`{m}`' for m in missing)}")
            if extra:
                parts.append(f"unknown {', '.join(f'`{e}`' for e in extra)}")
            raise RevlError(filename, line,
                            f"record literal for `{expected}` has {'; '.join(parts)}",
                            repair=record_repair(filename, line, expected,
                                                 missing, extra))
        for name, value in node.get("fields") or []:
            check_ir(value, declared.get(name), tenv, types, services, filename,
                     line, f"field `{name}` of `{expected}`")
        return
    ehead, eargs = parse_type(expected)
    if kind == "list" and ehead == "List":
        for item in node.get("items") or []:
            check_ir(item, eargs[0] if eargs else None, tenv, types, services,
                     filename, line, f"element of `{expected}`")
        return
    if kind == "if":
        cond_t = infer_ir(node.get("cond"), tenv, types, services, filename, line)
        refuse_no_result_node(node.get("cond"), cond_t, tenv, types, services,
                              filename, line, TERNARY_COND_WHERE)
        check_ir(node.get("then"), expected, tenv, types, services, filename,
                 line, where)
        check_ir(node.get("else"), expected, tenv, types, services, filename,
                 line, where)
        return
    if kind == "match":
        # per-arm check position, for the reason `check_ast` gives: the JOIN of
        # disagreeing arms is None (unknown), so one `compatible` on the joined
        # type passes silently where each arm individually would be refused.
        scrutinee_t = infer_ir(node.get("scrutinee"), tenv, types, services,
                               filename, line)
        refuse_no_result_node(node.get("scrutinee"), scrutinee_t, tenv, types,
                              services, filename, line, SCRUTINEE_WHERE)
        for arm in node.get("arms") or []:
            inner = dict(tenv)
            bind = arm.get("bind")
            if bind is not None:
                payload_type = arm.get("payload_type")
                if payload_type is not None:
                    inner[bind] = payload_type
                else:
                    inner.pop(bind, None)
            check_ir(arm.get("body"), expected, inner, types, services,
                     filename, line, where)
        return
    if kind == "record_update":
        # docs/records.md §3: the result is the base's type. `infer_ir` runs the
        # per-field update checks; the expectation is checked against the base.
        base_t = infer_ir(node, tenv, types, services, filename, line)
        if base_t and not compatible(expected, base_t, types):
            raise mismatch(filename, line, where, expected,
                           render_type(base_t) or base_t)
        return
    actual = infer_ir(node, tenv, types, services, filename, line)
    struct = structural_fields(actual)
    if struct is not None and isinstance(spec, dict) \
            and spec.get("kind") == "record":
        # the declared boundary where a structural record meets the nominal one
        # (item 71) — named field-wise, exactly as `check_ast` names it
        declared = spec.get("fields", {})
        missing = sorted(set(declared) - set(struct))
        extra = sorted(set(struct) - set(declared))
        if missing or extra:
            parts = []
            if missing:
                parts.append(f"missing {', '.join(f'`{m}`' for m in missing)}")
            if extra:
                parts.append(f"unknown {', '.join(f'`{e}`' for e in extra)}")
            raise RevlError(filename, line,
                            f"{where} expects `{expected}`, but the record has "
                            f"{'; '.join(parts)}")
        for name, ftype in struct.items():
            if ftype and not compatible(declared.get(name), ftype, types):
                raise mismatch(filename, line, f"field `{name}` of `{expected}`",
                               declared.get(name), ftype)
        return
    if actual and not compatible(expected, actual, types):
        raise mismatch(filename, line, where, expected, actual,
                       why=unresolved_nominal_reason(expected, actual, types))
    refuse_no_result_node(node, actual, tenv, types, services, filename, line,
                          where, expected)

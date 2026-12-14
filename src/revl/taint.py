"""Taint and provenance — static information-flow (roadmap item 249, Slice A).

The security property, in one line: **untrusted input cannot DIRECTLY create
authority.** A value that returns across an untrusted-origin boundary is
`Untrusted[T]`; a sink that grants authority (a shell command, a capability
name, a policy update) declares its parameter `Trusted[T]`; the checker refuses
an `Untrusted[T]` reaching a `Trusted[T]` sink unless a declassifier sits on the
data-flow path. The refusal is a compile error tagged **G9** — upstream of every
runtime, the repair signal itself.

This is the STATIC half (Slice A) of docs/design/249-taint-provenance.md: a
qualifier on declared types plus a monotone set-union propagation over
expressions, the companion of the emission fixed point
(`emission_analysis._emitting_capabilities`) it deliberately mirrors. The runtime
tag (Slice B) that makes the coarse static origin exact queues behind item 243
Slice 2 and is not built here.

Design decisions realised:

* **Decision 2 — the lattice** is the powerset of origin labels ordered by
  inclusion: bottom `{}` is trusted, join is set union, so a trusted prefix never
  launders an untrusted suffix (`taint(a + b) = taint(a) ∪ taint(b)`).
* **Decision 3 — declassification** is auditable and never silent. Two static
  declassifiers ship here: a **checked parser** (a `verified fn` returning
  `Trusted[T]`, total by G7 so malformed input cannot slip through) and the
  explicit **`endorse(...)`** operator. The third — a human approval edge — is
  the item-246 hook and is deferred to Slice C.
* **Decision 4 — the refusal sinks** are the positions where an untrusted value
  *is* authority; a parameter declared `Trusted[T]` marks one, exactly external
  proposal #10's `Untrusted[Str] -> shell command` refusal.

Orthogonality (open question 2, resolved to *qualifier*): `Untrusted[T]` and
`Trusted[T]` are qualifiers orthogonal to the base type. They are stripped off
the declared types the base checker sees (into this module's side-table), so
base typing, method lookup and the emitted IR are byte-identical for any program
that uses no qualifier. Only the taint verdict is new.
"""

from __future__ import annotations

import dataclasses
import re
import warnings
from dataclasses import dataclass, field

from . import retention as _retention
from .errors import RevlError
from .plain import plain as _plain
from .typecheck import parse_type, format_type, FN_HEAD, is_function_type


class LiteralSecretDefaultWarning(UserWarning):
    """A component config field declared `Secret[T]` carries a LITERAL default
    (roadmap item 256 Slice 3; issue #192).

    What `Secret[T]` buys is redaction at the boundaries the marking reaches:
    the `<name>.config` run trace, WAL records, seam failure text, MCP
    approval tickets. It does NOT make the value absent from the compiled
    artifact. A default is written by the author into the source, so it
    lowers into the IR like any other default (`lower._ir_config_field`) and
    into the emitted `ConfigSchema` — the `secret` flag rides ALONGSIDE the
    plaintext there, it does not replace it.

    That is by construction and stays legal: a canary fixture needs a real
    value in place to detect a leak, which is why this warns rather than
    refusing. The risk it addresses is the READER's, not the mechanism's —
    someone writing `config { api_key: Secret[Str] = "sk-live-..." }` may
    believe the type is protecting that literal.

    The form with no value anywhere in the source or the IR is item 256's
    `secret NAME for CAP` (`parser.SecretDecl`, which has `name`, `capability`
    and `line` and NO value field): the runtime resolves the value against the
    name and injects it into the bound capability's extern bodies only."""

# a qualifier head standing on its own (not the tail of a longer identifier such
# as a user type `MyTrusted[T]`), used only as the byte-identity fast-path guard
_QUALIFIER_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:Untrusted|Trusted|Secret|Retained)\[")

# The four qualifier heads. Orthogonal to the base type (open question 2).
# `Secret` (item 256 Slice 3) is the confidentiality qualifier of section 7: a
# `Secret[T]` value is a real, projectable value the language reads and computes
# with, fenced not by an absent eliminator but by the flow walk refusing it at
# disclosure sinks (the `confidential` origin, DISJOINT from the bound key's
# `secret`).
# `Retained` (item 472) is the fourth member and the one with a SECOND bracket
# argument: `Retained[T, <policy>]` names the `retention <policy> { ... }`
# declaration carrying the deadline, the residence, the legal-hold exception,
# the allowed deleters and whether derivatives are covered. The policy name is
# stripped off with the qualifier, so the base checker and every emitter still
# see a bare `T` and the IR stays byte-identical (`revl.retention`).
_QUALIFIERS = ("Untrusted", "Trusted", "Secret", "Retained")

# How many bracket arguments each head accepts. All but `Retained` take exactly
# one; `Retained[T, <policy>]` takes a second that is a LABEL rather than a
# type. The arity is checked before a head is treated as a qualifier, which is what
# `strip_qualifiers` and `top_qualifier` check before treating a head as a
# qualifier at all (a user type named `Retained` with three arguments is not
# this qualifier and is left alone).
_QUALIFIER_ARITY = {"Untrusted": (1,), "Trusted": (1,), "Secret": (1,),
                    "Retained": (1, 2)}

# What a confidential value looks like once it leaves the process. A `Secret[T]`
# declaration authorises disclosure to the DECLARED RECEIVER and to nobody else;
# every durable or agent-visible rendering of that value (the WAL, the recorded
# timeline, an MCP response, the run log) carries this placeholder in its place.
#
# The string is part of the WAL's on-disk contract, so it is defined ONCE here
# and mirrored by `backends/python/confidential.py` (which must stay importable
# with no `revl` on the path — an emitted program runs against the backend tree
# alone). `tests/test_secret_externalization.py` pins the two to the same bytes.
REDACTED_SECRET = "<redacted:secret>"

# Coarse origin classes the static half tracks (Decision 2). The exact host in
# `web:example.com` is a runtime refinement filled by Slice B. `secret` (item 256
# Slice 1, the bound provider key) and `confidential` (item 256 Slice 3, the
# `Secret[T]` value qualifier) are DISJOINT: no sink and no declassifier admits
# both, which is what keeps the permissive `Secret[T]` receiver rule unreachable
# by a bound key and the total-refusal bound-key rule unreachable by a `Secret[T]`
# value (CRITICAL 1 fix, §4a / §7).
# `screen` (item 521 Slice 2, docs/design/532-typed-computer-use.md §5) is an
# ordinary origin class: a screenshot, an OCR result and a window title are
# content, and `docs/prompt-injection-resistance.md` already states the rule for
# content. It is listed HERE and not only in `_SOURCE_CLASS_SCOPES` because
# `_origin_of` resolves an origin by the token's dotted head, so a class absent
# from this set mints the literal token (`screen.observe`) as its origin, which
# no source-class test, no `route model` arm and no policy rule would match.
_ORIGIN_CLASSES = {"web", "net", "fs", "model", "input", "secret",
                   "confidential", "screen"}

# The same set, public and frozen, for the surfaces that key a DECLARATION by an
# origin class rather than derive one: `route model`'s arms (item 512,
# `revl.model_route`). One vocabulary, read from the lattice that defines it, so
# a new origin class cannot reach the checker without reaching that surface too.
ORIGIN_CLASSES = frozenset(_ORIGIN_CLASSES)

# Slice D: the two DERIVED classes. Sink-ness and source-ness are read off the
# granting side's declared capability scope, never from an author qualifier —
# `_sink_of`/`_origin_of` are the derivation, `_SINK_CLASS_SCOPES` the sink-class
# set of residual-risk 5. `policy` binds the moment a policy-writing crossing
# exists in-language (none does today; the scope is reserved so the row is ready).
#
# `ui` (item 521 Slice 2) is a sink class for the same reason `shell` is: a UI
# actuation is a position where the value IS the authority. Which control gets
# clicked, which field receives generated key input, which target is fetched to
# the host — each is chosen by the argument, so an untrusted argument chooses
# the boundary crossing. The head rule is refined by ONE verb: `ui.find` is a
# source and not a sink (`ui_family.is_taint_sink`, and the argument is written
# down there), because it is the family's declared consumer of observed content.
_SINK_CLASS_SCOPES = {"shell", "exec", "terminal", "policy", "ui"}
# scopes whose emission return mints a source under taint-strict mode. `secret`
# is deliberately excluded — it arrives with item 256's own bound-emission rule,
# not the generic strict derivation.
#
# `screen` (item 521 Slice 2) is here so that screen-derived content is untrusted
# BY DERIVATION rather than by an author remembering to write `Untrusted[Str]`.
# Measured on `7a1f2793` before this landed: with the qualifier written out, a
# screen-derived value reaching a shell sink was refused under G9; with the
# qualifier removed and nothing else changed, the same program was admitted. That
# is the fail-open direction, and it contradicts item 521's own premise that
# every UI target is untrusted input rather than a trusted reference.
_SOURCE_CLASS_SCOPES = {"web", "net", "fs", "model", "input", "screen"}


def _model_crossing_of(capabilities) -> str | None:
    """The `model.*` capability token a crossing declares, or None (item 514).

    A thin forwarder to `model_route.model_crossing_of`, imported lazily
    because `revl.model_route` reads `ORIGIN_CLASSES` from this module and a
    top-level import would close the cycle. The rule itself lives beside the
    other placement rules, which is where a reader looks for it.
    """
    from . import model_route as _mr  # noqa: PLC0415 - import cycle

    return _mr.model_crossing_of(capabilities)


def _sink_of(capabilities) -> str | None:
    """The derived sink-class a crossing's capability scope grants (Slice D), or
    `None` when the scope is not a sink. Sibling of `_origin_of`: a shell / exec /
    terminal-scoped crossing is a sink even with no `Trusted[T]` qualifier, because
    sink-ness comes from the side that grants authority, not from the author.

    One refinement below the head, and it is the registry's call rather than
    this module's: a computer-use token under the `ui` root is a sink only when
    `ui_family.is_taint_sink` says so, which excludes `ui.find` (item 521
    Slice 2, design §5 — `ui.find` consumes observed content and produces a
    claim, so treating its arguments as authority would make the family's own
    observe/find/click program unwritable without endorsing the observation
    before anything had looked at it)."""
    from . import ui_family as _uif  # noqa: PLC0415 - leaf module, no cycle

    from .emission_analysis import cap_head  # noqa: PLC0415 - lazy, avoids cycle
    for cap in capabilities or ():
        token = str(cap).split("(", 1)[0]
        head = cap_head(str(cap))
        if head in _SINK_CLASS_SCOPES:
            if _uif.is_reserved(token) and not _uif.is_taint_sink(token):
                continue
            return head
    return None


# --------------------------------------------------------------- type surgery

def strip_qualifiers(type_name: str | None) -> str | None:
    """Remove every `Untrusted[...]`/`Trusted[...]` wrapper, anywhere in the
    type, leaving the bare base type the rest of the checker reasons about.

    `Untrusted[Str]` -> `Str`; `List[Trusted[Int]]` -> `List[Int]`;
    `Result[Trusted[Int], Str]` -> `Result[Int, Str]`. Idempotent, and a no-op
    on any type that carries no qualifier (byte-identity for existing programs).
    """
    if not type_name or not _has_qualifier(type_name):
        # No qualifier anywhere: return the string VERBATIM. Never round-trip a
        # qualifier-free type through parse_type/format_type — that would
        # renormalise spacing (`Map[Str,Int]` -> `Map[Str, Int]`) and break
        # byte-identity for programs that use no taint annotation.
        return type_name
    head, args = parse_type(type_name)
    if head in _QUALIFIERS and len(args) in _QUALIFIER_ARITY[head]:
        # args[0] is the base type; a second argument (only `Retained`'s policy
        # name) is a LABEL, not a type, and is dropped here with the head.
        return strip_qualifiers(args[0])
    if not args:
        return head
    stripped = [strip_qualifiers(a) for a in args]
    if head == FN_HEAD:
        return format_type(FN_HEAD, stripped)
    return format_type(head, stripped)


def _has_qualifier(type_name: str | None) -> bool:
    """Whether any `Untrusted[...]`/`Trusted[...]` qualifier head appears, as a
    standalone head. The byte-identity fast path: a type with none is returned
    verbatim, never round-tripped through parse_type/format_type."""
    return bool(type_name) and _QUALIFIER_RE.search(type_name) is not None


def top_qualifier(type_name: str | None) -> str | None:
    """The qualifier head if the *outermost* head is one, else None. Arity is
    checked, so a user type that merely shares a name is not mistaken for a
    qualifier (`Retained[A, B, C]` is not `Retained[T, <policy>]`)."""
    if not type_name:
        return None
    head, args = parse_type(type_name)
    if head in _QUALIFIERS and len(args) in _QUALIFIER_ARITY[head]:
        return head
    return None


def _holds_qualifier(type_name: str | None, wanted: str) -> bool:
    """True if a `wanted` qualifier head sits anywhere the value itself
    reaches: the outermost head, or a container argument (`Result`, `Opt`,
    `List`, `Map`, a tuple, a generic). A function type's arguments are not
    descended, for the reason :func:`mentions_secret` gives."""
    if not type_name:
        return False
    if top_qualifier(type_name) == wanted:
        return True
    if is_function_type(type_name):
        return False
    _head, args = parse_type(type_name)
    return any(_holds_qualifier(a, wanted) for a in args)


def source_qualifiers(type_name: str | None) -> tuple:
    """Every qualifier a declared RETURN mints a taint source from, in the
    order `Untrusted`, `Secret`: empty, one, or both. See
    :func:`source_qualifier` for the positions read."""
    top = top_qualifier(type_name)
    if top is not None and top not in ("Untrusted", "Secret"):
        return ()
    return tuple(q for q in ("Untrusted", "Secret")
                 if _holds_qualifier(type_name, q))


def source_qualifier(type_name: str | None) -> str | None:
    """The PRIMARY qualifier a declared RETURN mints a taint source from:
    `Untrusted` or `Secret`, or None.

    The outermost head decides when it is a qualifier. Otherwise the qualifier
    is read wherever it sits in a container (issue #3192): a crossing declared
    `-> Result[Secret[Str], Str]` (the only spelling a fallible lease has) or
    `-> Opt[Untrusted[Str]]` hands back the very bytes the unwrapped spelling
    does, so the value it returns carries the same origin, and a `match` or `?`
    that unwraps it carries the origin on to the payload. The whole returned
    value carries it, the `Err` payload included: the walk has no per-variant
    taint, and over-approximating is the sound direction. When a type holds
    both (`Result[Untrusted[T], Secret[E]]`) the primary is the outermost
    qualifier when there is one, else `Untrusted`, and the mint adds the other
    origin beside it (`_also_origins`, `TaintModel.source_also`), so the value
    is refused at an authority sink and at a disclosure sink alike."""
    top = top_qualifier(type_name)
    if top in ("Untrusted", "Secret"):
        return top
    quals = source_qualifiers(type_name)
    return quals[0] if quals else None


def _also_origins(type_name: str | None, capabilities) -> frozenset:
    """The origins a declared return mints BESIDE its primary one: the
    origin of each qualifier :func:`source_qualifiers` finds that is not
    :func:`source_qualifier`'s (issue #3192)."""
    primary = source_qualifier(type_name)
    also = set()
    for qual in source_qualifiers(type_name):
        if qual == primary:
            continue
        also.add(_origin_of(capabilities) if qual == "Untrusted"
                 else CONFIDENTIAL_ORIGIN)
    return frozenset(also)


def _mentions_trusted(type_name: str | None) -> bool:
    """True if a `Trusted[...]` head appears anywhere in the type. This is how a
    checked-parser declassifier is recognised even when it wraps its result, e.g.
    `Result[Trusted[Int], ParseError]` (Decision 3.1)."""
    if not type_name:
        return False
    head, args = parse_type(type_name)
    if head == "Trusted":
        return True
    return any(_mentions_trusted(a) for a in args)


def retained_policy(type_name: str | None) -> str | None:
    """The policy name a `Retained[T, <policy>]` declaration carries, or None.

    Read off the OUTERMOST head only, like `confidential_params`' rule and for
    the same reason: this is a REFUSAL input, and reading it out of a container
    would newly refuse programs that compile today. A `Retained[T]` with no
    policy argument is refused by name in `extract_and_normalize` rather than
    silently treated as unretained — a retention qualifier with no policy is an
    annotation nothing can enforce, which is the failure item 472's design note
    exists to avoid."""
    if not type_name:
        return None
    head, args = parse_type(type_name)
    if head != "Retained":
        return None
    return args[1] if len(args) == 2 else ""


def mentions_secret(type_name: str | None) -> bool:
    """True if a `Secret[...]` head appears anywhere the VALUE ITSELF reaches.

    The sibling of :func:`_mentions_trusted`, and the rule that decides which
    declarations get a confidentiality stamp in the IR. `top_qualifier` answers
    only for the OUTERMOST head, which is where the qualifier is written in the
    common case; a declaration that wraps the confidential payload in a type
    constructor writes it one level in:

        extern witnessed fn lease(...) -> Result[Secret[Str], Str]

    The bytes crossing there are exactly as confidential as `Secret[Str]`'s, so
    the marking has to follow the value rather than the spelling. `Result`,
    `Opt`/`Option`, `List`, `Map`, a tuple and a declared record are all
    containers whose value graph physically carries the secret bytes — and the
    runtime funnels that consume this marking are themselves value-graph walks
    (`confidential.register_secret_tree` / `redact_value` recurse into exactly
    those containers), so recursing here is what makes the two halves agree.

    The ONE argument position that is not a container is a FUNCTION type's:
    `Fn[Secret[Str], Int]` (and its `(Secret[Str]) -> Int` spelling) declares
    what a closure will one day be CALLED WITH, not what the closure value holds.
    A closure carries no confidential bytes for a redactor to find, so marking it
    would redact a `<function ...>` repr while the real disclosure — the call —
    happens elsewhere and is caught at its own crossing. Descending there would
    also silently promote whole containers of ordinary callbacks, which is
    exactly the over-redaction `SecretIndex` is careful to bound.

    The static refusal walk mints its source from the same positions (see
    :func:`source_qualifier`, issue #3192): a declared return that hands the
    secret back inside a container is a `confidential` source as well as a
    stamped one, so the stamp and the flow refusal agree on the value."""
    if not type_name:
        return False
    head, args = parse_type(type_name)
    if head == "Secret":
        return True
    if is_function_type(type_name):
        return False
    return any(mentions_secret(a) for a in args)


def secret_witness_position(type_name: str | None) -> bool:
    """True if a witnessed extern's declared return puts a `Secret[...]` in the
    position its WITNESS is read out of — the `Ok` arm of `Result[W, E]`.

    The narrower sibling of :func:`mentions_secret`, and the one a WAL writer
    wants. A witnessed extern's durable discharge-descriptor records the Ok
    witness as the inverse's referent argument, so `Result[Secret[Str], Str]`
    puts a confidential value on disk while `Result[Str, Secret[Str]]` — the
    same declaration with the qualifier on the error arm — does not. Reading
    `secret_return` alone would redact both and lose the second one's referent
    for nothing.

    This reads the extern's OWN return type, which is the whole story only when
    the author spells the marking there. The same value is confidential when the
    author spells it on the receiving side instead — see
    :func:`witness_receiver_position`, which must be consulted alongside this
    one."""
    if not type_name:
        return False
    head, args = parse_type(type_name)
    return head == "Result" and len(args) == 2 and mentions_secret(args[0])


def _mentions_binder(node, name: str) -> bool:
    """True when the expression reads the variable `name` anywhere inside it —
    including nested in a container, since the witness a WAL records is the
    value, not its spelling at the argument position."""
    from .parser import ExprVar

    if isinstance(node, (list, tuple)):
        return any(_mentions_binder(item, name) for item in node)
    if not (dataclasses.is_dataclass(node) and not isinstance(node, type)):
        return False
    if isinstance(node, ExprVar):
        return node.name == name
    return any(_mentions_binder(getattr(node, f.name, None), name)
               for f in dataclasses.fields(node))


def _iter_calls(node):
    """Every call node in an expression, outermost first."""
    from .parser import ExprCall

    if isinstance(node, (list, tuple)):
        for item in node:
            yield from _iter_calls(item)
        return
    if not (dataclasses.is_dataclass(node) and not isinstance(node, type)):
        return
    if isinstance(node, ExprCall):
        yield node
    for f in dataclasses.fields(node):
        yield from _iter_calls(getattr(node, f.name, None))


def witness_receiver_position(decl, declared_params: dict) -> bool:
    """True when a witnessed extern's declared INVERSE takes the witness through
    a parameter the author declared `Secret[...]`.

    The receiving-side spelling of :func:`secret_witness_position`. An extern
    may say where its confidential bytes are by qualifying what it hands back:

        extern witnessed fn lease(...) -> Result[Secret[Str], Str] undo release(result)

    or by qualifying what its inverse takes:

        extern pure fn release(lease: Secret[Str]) -> Unit = @py { ... }
        extern witnessed fn lease(...) -> Result[Str, Str] undo release(result)

    Both describe the same bytes at the same position — the inverse's referent
    argument, which is exactly what a witnessed step's durable
    discharge-descriptor writes. The second spelling is accepted by the checker
    (the inverse's parameter type is checked at lowering, so it is load-bearing
    rather than decorative) but reads the qualifier off the INVERSE, and an
    extern's own return is the only type the first spelling consults. A tier
    whose WAL writer decides the referent's fate from the resulting stamp alone
    therefore wrote the confidential value out verbatim.

    `declared_params` maps a module-level callable's name to its parameter types
    as declared, captured BEFORE this pass strips the qualifiers off them."""
    undo = getattr(decl, "undo", None)
    if undo is None:
        return False
    for call in _iter_calls(undo):
        callee = getattr(call, "callee", None)
        name = getattr(callee, "name", None)
        params = declared_params.get(name) if name else None
        if not params:
            continue
        for index, arg in enumerate(getattr(call, "args", ())):
            if index >= len(params):
                break
            if mentions_secret(params[index]) and _mentions_binder(arg, "result"):
                return True
    return False


def _origin_of(capabilities) -> str:
    """The coarse origin label a crossing mints, derived from its declared
    capability scope, never guessed (Decision 2, the G8 caveat). `emission[web]`
    -> `web`; `emission[web.fetch]` -> `web`; an unscoped crossing -> `input`.

    The computer-use registry is consulted FIRST, for the one token whose head
    does not answer the question: `ui.find`'s head is the SINK root, so the head
    rule would mint the literal string `ui.find` as an origin that no source
    class, no `route model` arm and no `<origin>-taint` policy rule matches. It
    mints `screen`, because what makes a resolved target untrusted is that it
    was derived by looking at a screen (item 521 Slice 2, design §5)."""
    from . import ui_family as _uif  # noqa: PLC0415 - leaf module, no cycle

    for cap in capabilities or ():
        token = str(cap).split("(", 1)[0]
        ui_origin = _uif.source_origin(token)
        if ui_origin is not None:
            return ui_origin
        head = token.split(".", 1)[0]
        if head in _ORIGIN_CLASSES:
            return head
        return str(cap)
    return "input"


# ------------------------------------------------------------------- the model

@dataclass
class TaintModel:
    """The per-name taint facts extracted from declarations, once, for the whole
    program. Everything the flow walk needs, keyed by callable name."""

    # extern name -> the coarse origin its return mints (declared `Untrusted[T]`)
    sources: dict[str, str] = field(default_factory=dict)
    # origins a source mints BESIDE its `sources` entry, for a declared return
    # that holds both an `Untrusted[...]` and a `Secret[...]` (issue #3192).
    # Read where `_taint_of_call` mints a source.
    source_also: dict[str, frozenset] = field(default_factory=dict)
    # callable name -> {param_index: base_type} for params declared `Trusted[T]`
    sinks: dict[str, dict[int, str | None]] = field(default_factory=dict)
    # callable name -> {param_index: origin} for params declared `Untrusted[T]`
    untrusted_params: dict[str, dict[int, str]] = field(default_factory=dict)
    # item 256 Slice 3: callable name -> {param_index: `confidential`} for params
    # declared `Secret[T]`. The sibling of `untrusted_params`, and the INSIDE half
    # of `secret_receivers`: the `Secret[T]` declaration authorises the crossing TO
    # this callable, and `secret_receivers` (read at the CALL SITE) admits it, but
    # inside the implementing body the parameter is still a confidential value. Seed
    # it here or the receiver body becomes a self-mintable universal declassifier —
    # `logit(x)`/`prompt(x)` on its own parameter would disclose the secret with no
    # `endorse`, no `declassify:confidential` token, and nothing on the audit surface.
    confidential_params: dict[str, dict[int, str]] = field(default_factory=dict)
    # verified fns whose return declares `Trusted[...]` — parser declassifiers
    declassifiers: set[str] = field(default_factory=set)
    # a human sink label for the diagnostic, keyed by callable name
    sink_kind: dict[str, str] = field(default_factory=dict)
    # Slice C: callable name -> the origins it is DECLARED to be allowed to
    # `endorse[<origin>]` in its body (the `endorse[web] fn ...` slot, or the
    # slot on the service operation a provide method implements). An `endorse`
    # whose origin is not in this set is refused at admission.
    declared_endorse: dict[str, frozenset] = field(default_factory=dict)
    # item 256: the capability tokens that carry a bound secret, and the names of
    # every declared extern. `secret_caps` is non-empty exactly when the program
    # binds a secret (so it engages the flow walk, and only then); `extern_names`
    # lets the crossing raises tell a real host-extern crossing (which must refuse
    # a `secret` argument) from a builtin constructor (`Ok`/`Some`/record/list),
    # which merely nests the secret and is caught at the container's own crossing.
    secret_caps: frozenset = field(default_factory=frozenset)
    extern_names: frozenset = field(default_factory=frozenset)
    # item 256 Slice 3: callable name -> the param indices declared `Secret[T]`,
    # the DECLARED disclosure receivers (§7b). A `confidential` value crosses a
    # boundary only where the receiving side declares it here, the dual of 249's
    # `Trusted[T]` sink; everywhere else a `confidential` value is refused. This is
    # kept DISJOINT from `sinks`: a `Secret[T]` param is not an authority sink (it
    # never refuses an `Untrusted[T]` value), it is a confidentiality receiver. A
    # `secret`-origin bound key is NEVER admitted here (only `confidential` is),
    # which is the A8 / CRITICAL 1 guarantee.
    secret_receivers: dict[str, set[int]] = field(default_factory=dict)
    # component name -> the config field names declared `Secret[T]`. The THIRD
    # place the `confidential` origin is minted, beside a `Secret[T]` extern
    # return and a `Secret[T]` parameter. A config field is an ordinary readable
    # binding inside every method of its component (`config.api_key`), so
    # without this the declared marking reached the emitters (which read it to
    # keep the value out of the run log) but never reached the ORIGIN LATTICE:
    # `config.api_key` was seeded CLEAN and was therefore invisible to every §7
    # rule, the provide-method return crossing included.
    secret_config: dict[str, frozenset] = field(default_factory=dict)
    # The components whose `handoff <key>: Map[K, V]` mentions `Secret[...]`:
    # a read off that Map is confidential (`handoff_secret_seed`).
    secret_handoff: set = field(default_factory=set)
    # issues #3122/#3128: the declarations that make a lowered bare call an
    # emission crossing. Lowering ERASES the `emit` marker on a call written in
    # value position (`let r = emit svc.op(x)`, a nested `emit`, a ternary arm),
    # so the flow walk cannot tell a crossing from an ordinary call by the node
    # alone and has to re-derive it from the declaration. `emission_externs`
    # names the host emissions; `service_emissions` maps a service name to the
    # operations it declares `emission`; `component_requires` maps a component to
    # its `requires` key -> service bindings, which is how a `target: req` call
    # node resolves to the service whose declaration decides the question.
    emission_externs: frozenset = field(default_factory=frozenset)
    service_emissions: dict[str, frozenset] = field(default_factory=dict)
    component_requires: dict[str, dict[str, str]] = field(default_factory=dict)
    # item 472: the validated `retention <name> { ... }` policies, keyed by name
    # (`revl.retention.RetentionPolicy`). Empty for every program that declares
    # none, which is what keeps the whole retention surface inert.
    retention_policies: dict = field(default_factory=dict)
    # item 472: callable name -> {param_index: `retained:<policy>`} for params
    # declared `Retained[T, <policy>]`. The sibling of `confidential_params`, and
    # seeded into the receiving body's environment for the same reason: the
    # qualifier states what the value IS, so the body has to see it or the
    # receiver becomes a laundering point for its own parameter.
    retained_params: dict[str, dict[int, str]] = field(default_factory=dict)
    # item 472: callable name -> the DURABLE-STORAGE scope head its declared
    # capability grants (`retention.PERSISTENCE_SINK_SCOPES`). The persistence
    # equivalent of `_SINK_CLASS_SCOPES`: a crossing is a persistence sink
    # because of the capability it declares, never because of an author
    # qualifier. This is the sink set the retention refusal fires at.
    persistence_sinks: dict[str, str] = field(default_factory=dict)
    # item 472: the ONE instant this compile compares every retention deadline
    # against (`retention.evaluation_instant`). Held on the model so the whole
    # program is checked against one clock reading rather than one per call site.
    retention_as_of: object = None
    # issue #2695: callable name -> the validated `retention.Derivation` its
    # `derives <class> of <param>` clause declares. The result of a call to the
    # callable carries `Derivation.origin`, a retention origin under the named
    # parameter's policy with the declaration appended, so the persistence
    # refusal follows the derivative and can name it. Empty for every program
    # that declares no derivation, which keeps the whole surface inert.
    derivations: dict = field(default_factory=dict)
    # item 514: callable name -> the `model.*` capability token its declared
    # capability grants (`model_route.model_crossing_of`). The model-placement
    # sibling of `persistence_sinks`, derived the same way and for the same
    # reason: a crossing is a MODEL crossing because of the capability the
    # granting side declared, never because of its name or an author
    # annotation. This is the crossing set the origin ceiling fires at.
    model_crossings: dict[str, str] = field(default_factory=dict)
    # item 514: the route table `model_route.check` returns, as
    # `{component: {action: {origin: {role, residence}}}}`. Taken from the
    # checker that already validated it (design note section 9: 514 inherits
    # this shape and must NOT re-derive it from the AST). Empty for every
    # program that declares no `route model` block, and a component absent from
    # it declared none, which is the fact the `unrouted` verdict reads.
    model_routes: dict = field(default_factory=dict)
    # item 512 slice 4: the program's validated `model role` table, as
    # `{name: Role}`, from the same `revl.model_route` pass. It is what makes a
    # `model.<tail>` capability token readable as a PLACEMENT rather than as an
    # operation name: the tail names a role only when a role by that name was
    # declared, so a program that declares none leaves every `model.*` crossing
    # exactly the operation token it has always been.
    model_roles: dict = field(default_factory=dict)

    @property
    def active(self) -> bool:
        """Whether any taint surface exists at all. A program with no qualifier
        and no endorse slot engages nothing — the flow walk is skipped and stays
        byte-identical. A bound secret mints a `secret` source, so it engages the
        walk through `sources` (item 256); a `Secret[T]` receiver engages it
        through `secret_receivers` (item 256 Slice 3); a `route` clause engages it
        through `untrusted_params` (item 457 — a routed operation's parameters are
        request values, so the operation carries an `input` origin whether or not
        the author wrote a qualifier).

        A `route model` block engages it too, through `model_routes` (item 512
        slice 4). That entry is NOT a taint surface and is the odd one here, so
        the reason is worth writing down: the crossing side asks where a call
        GOES, which is a property of the capability token and the block, and no
        value has to be tainted for the question to have an answer. Gating it
        behind a qualifier would make a placement rule that fires only on the
        programs that happen to carry one - a rule silently inactive over most
        of its own surface, which is the fail-open shape the item exists to
        remove. A program with no block is unaffected, so nothing that compiles
        today starts walking."""
        return bool(self.sources or self.sinks or self.untrusted_params
                    or self.declassifiers or self.declared_endorse
                    or self.secret_receivers or self.secret_config
                    or self.secret_handoff or self.retained_params or self.retention_policies
                    or self.derivations or self.model_routes)


def _sink_kind_for(name: str, capabilities) -> str:
    """A best-effort human name for a sink, for the diagnostic (Decision 4)."""
    from . import ui_family as _uif  # noqa: PLC0415 - leaf module, no cycle

    caps = {str(c).split("(", 1)[0].split(".", 1)[0]
            for c in (capabilities or ())}
    if "shell" in caps or "terminal" in caps or "exec" in caps:
        return "a shell command"
    if "policy" in caps:
        return "a policy update"
    # item 521 Slice 2: named by the ROLE, not the root, so the diagnostic says
    # what makes the position authority. `ui.find` never reaches here (it is not
    # a sink), so the phrase is never printed for a read.
    if any(_uif.is_taint_sink(str(c)) for c in (capabilities or ())):
        return "a UI actuation"
    if "cap" in caps or "capability" in caps:
        return "a capability name"
    return f"the trusted sink `{name}`"


def _retention_hint(policy, scope: str) -> str:
    """The one repair line every `G-RETAIN` refusal carries. Written once so the
    declaration-level and the flow-level refusal cannot drift apart on the
    advice they give."""
    until = policy.until.isoformat().replace("+00:00", "Z")
    covered = ", ".join(policy.derivatives) or "no derivative class"
    deleters = ", ".join("`" + d + "`" for d in policy.deleters)
    return (
        "`retention " + policy.name + "` says this data may be kept until "
        + until + " in residence `" + policy.residence + "`, and the deadline "
        "has passed. Erase it and keep the receipt (`revl erase-report`, then "
        "`revl.retention.make_receipt` over the replicas and derivatives the "
        "policy covers - " + covered + " is covered, and each derivative that "
        "is NOT is reported as such rather than claimed erased); or extend "
        "`until` if the retention basis really changed; or declare a `hold` on "
        "the policy, which overrides the deadline. Deletion may be requested "
        "by " + deleters + ". The sink is a `" + scope + "` crossing (item 472)")


def _refuse_retention_declaration(filename: str, ext, index: int, policy,
                                  scope: str, as_of, derivation=None) -> None:
    """A crossing DECLARES that it persists a `Retained[T, P]` value whose
    deadline has passed (G-RETAIN).

    Raised off the declaration alone, with no flow analysis and no call site
    required: the declaration is the statement that admitting this program
    admits writing this data to durable storage, and the checker is the
    admission gate. That makes the refusal a property of WHEN the program is
    admitted rather than of its text — the same source is admitted before the
    deadline and refused after it, which is the only reading of "past its
    retention deadline" a static checker can hold (see `revl.retention`'s module
    docstring for why, and for what this does not claim)."""
    param = ext.params[index]
    # issue #2695: when the crossing itself DECLARES that this argument is what
    # its derivative is made from, the refusal says so. One sentence rather than
    # a second code: the guarantee is still "past-deadline data may not be
    # written", and the derivation is the fact that identifies the write.
    made = ""
    if derivation is not None and derivation.source == param.name:
        made = (f" The argument is declared as the source of the "
                f"`{derivation.kind}` derivative (`derives {derivation.kind} "
                f"of {derivation.source}`), so this crossing writes that "
                "derivative.")
    raise RevlError(
        filename, ext.line,
        f"`{ext.name}` declares a persistence sink (`{scope}`) whose argument "
        f"{index + 1} (`{param.name}`) is `Retained[T, {policy.name}]`, and "
        f"that policy's retention deadline passed at "
        f"{as_of.isoformat().replace('+00:00', 'Z')} — data past its retention "
        f"deadline may not be written to durable storage (G-RETAIN)." + made,
        hint=_retention_hint(policy, scope),
        code="G-RETAIN", category="retention",
        plain=_plain("G-RETAIN", "past_deadline", ext.name))


def _resolve_policy_label(label: str, policies, filename: str, name: str,
                          line: int):
    """The policy a `Retained[T, <label>]` names, or a refusal by name.

    Shared by the qualifier read and the `derives` clause (issue #2695), so the
    two cannot drift apart on what "the policy this declaration names" means. A
    `Retained[T]` with no policy argument and one naming an undeclared policy
    are both refusals: an unresolvable policy is an annotation nothing can
    enforce, and shipping one would put a retention guarantee in the language
    the checker does not honour."""
    if not label:
        raise RevlError(
            filename, line,
            f"`{name}` declares `Retained[T]` with no retention policy",
            hint="write `Retained[T, <policy>]` naming a `retention "
                 "<policy> { ... }` declaration — a retention qualifier "
                 "with no policy carries no deadline, no residence and no "
                 "deleters, so nothing could enforce it (item 472)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "no_policy", name))
    policy = policies.get(label)
    if policy is None:
        declared = ", ".join(f"`{k}`" for k in sorted(policies)) or "none"
        raise RevlError(
            filename, line,
            f"`{name}` names retention policy `{label}`, which this program "
            f"does not declare",
            hint=f"declared policies: {declared}. Add `retention {label} "
                 "{ until: ..., residence: ..., deleters: ... }` (item 472)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "unknown_policy", name, policy=label))
    return policy


def _derivation_of(decl, policies, filename: str):
    """Validate the `derives <class> of <param>` clause on `decl` (issue #2695).

    Returns the `retention.Derivation` the clause declares, or None for a
    declaration that carries no clause. Every rule is a REFUSAL at the point of
    DECLARATION, which is what the item asks for: the named input must be a real
    parameter declared `Retained[T, <policy>]`, the class must be one of the
    closed `DERIVATIVE_CLASSES`, and the policy must COVER that class. A
    derivative of a class the policy does not cover is refused here rather than
    enumerated as `not-covered` at erasure time, because a declaration the
    receipt could never claim erased is not one the erasure can reach.

    A callable whose return already carries `Retained[T, <policy>]` may not
    also declare a derivation: the qualifier and the clause would be two claims
    about the same result, and the second one is what the receipt would trust."""
    clause = getattr(decl, "derivation", None)
    if clause is None:
        return None
    name = decl.name
    line = getattr(decl, "line", 0)
    if clause.kind not in _retention.DERIVATIVE_CLASSES:
        known = ", ".join(f"`{k}`" for k in _retention.DERIVATIVE_CLASSES)
        raise RevlError(
            filename, clause.line,
            f"`{name}` declares `derives {clause.kind} of {clause.source}`, "
            f"but `{clause.kind}` is not a derivative class",
            hint=f"the vocabulary is closed: {known}. A class no erasure path "
                 "can enumerate would read as a guarantee without being one "
                 "(item 472, issue #2695)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "derives_kind", name, kind=clause.kind))
    params = {p.name: p.type for p in decl.params}
    if clause.source not in params:
        declared = ", ".join(f"`{p}`" for p in params) or "none"
        raise RevlError(
            filename, clause.line,
            f"`{name}` declares `derives {clause.kind} of {clause.source}`, "
            f"but `{name}` has no parameter `{clause.source}`",
            hint=f"it declares {declared}; a derivation names the parameter "
                 "that carries the retained value the derivative is made from "
                 "(issue #2695)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "derives_input", name,
                         source=clause.source))
    label = retained_policy(params[clause.source])
    if label is None:
        raise RevlError(
            filename, clause.line,
            f"`{name}` declares `derives {clause.kind} of {clause.source}`, "
            f"but parameter `{clause.source}` is not `Retained[T, <policy>]`",
            hint="write the parameter as `" + clause.source + ": Retained[T, "
                 "<policy>]` — a derivation names the RETAINED value it is made "
                 "from, because that is where the policy, the deadline and the "
                 "covered derivative classes come from (issue #2695)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "derives_unkept", name,
                         source=clause.source))
    policy = _resolve_policy_label(label, policies, filename, name, line)
    if not policy.covers_derivative(clause.kind):
        covered = ", ".join(f"`{k}`" for k in policy.derivatives) or "none"
        raise RevlError(
            filename, clause.line,
            f"`{name}` declares `derives {clause.kind} of {clause.source}`, "
            f"but `retention {policy.name}` does not cover `{clause.kind}` "
            f"derivatives (it covers {covered})",
            hint="add `" + clause.kind + "` to the policy's `derivatives` "
                 "list, or declare a derivative class the policy covers. A "
                 "derivative the policy does not cover is refused HERE rather "
                 "than reported `not-covered` at erasure time, because the "
                 "receipt could not claim it erased (item 472, issue #2695)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "derives_uncovered", name,
                         kind=clause.kind, policy=policy.name))
    if retained_policy(getattr(decl, "returns", None)) is not None:
        raise RevlError(
            filename, line,
            f"`{name}` declares both a `Retained` return and `derives "
            f"{clause.kind} of {clause.source}`",
            hint="the derivation already gives the result the named "
                 "parameter's policy and the class it makes, so drop one of the "
                 "two: keep `derives <class> of <param>` and a bare return "
                 "type, or keep `Retained[T, <policy>]` and no derivation "
                 "(issue #2695)",
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "derives_twice", name))
    return _retention.Derivation(callee=name, kind=clause.kind,
                                 source=clause.source, policy=policy.name,
                                 line=clause.line)


def declared_derivations(program, filename=None) -> list:
    """Every `derives <class> of <param>` the program declares, validated.

    Reads a FRESHLY PARSED program, before `extract_and_normalize` strips the
    qualifiers: the clause's source parameter has to still be spelled
    `Retained[T, <policy>]` for the policy to resolve. The refusals are the same
    ones admission issues, because they are the same function (`_derivation_of`);
    a program that reaches here has nothing an operator could enumerate that the
    checker would not have admitted."""
    where = filename or getattr(program, "filename", "<derivation>")
    policies = _retention.policies(program, where)
    out: list = []
    for decl in (*(getattr(program, "externs", ()) or ()),
                 *(getattr(program, "fn_decls", ()) or ())):
        derivation = _derivation_of(decl, policies, where)
        if derivation is not None:
            out.append(derivation)
    return out


def extract_and_normalize(program, taint_strict: bool = False) -> TaintModel:
    """Read the qualifier surface off every declaration, build the `TaintModel`,
    and STRIP the qualifiers from the declared types in place so the base checker
    and every emitter see bare types (orthogonality / byte-identity).

    `taint_strict` (Slice D, D3) turns on DERIVED sinks and sources: with no
    qualifier at all, a shell/exec/terminal-scoped crossing's parameters become
    sinks and a web/net/fs/model/input-scoped emission's return mints its origin.
    Off by default and byte-identical when off; on only under the untrusted-author
    profile or an explicit `revl compile --taint-strict`, so plain programs never
    move (the permanent additivity line, docs/design/249-taint-provenance.md).

    Mutates `program` — safe because a program is freshly parsed per compile.
    """
    model = TaintModel()

    # item 256: the capabilities that carry a bound secret, and every extern name.
    # A bound emission extern (its declared capability is in `secret_caps`) mints
    # the `secret` origin on its return UNCONDITIONALLY below - a bound key is a
    # security-critical origin whose containment is not opt-in, so it is not gated
    # on `taint_strict` the way the generic derived sources are (4a.1).
    secret_caps = frozenset(
        s.capability for s in getattr(program, "secrets", ()) or () if s.capability)
    model.secret_caps = secret_caps
    model.extern_names = frozenset(
        ext.name for ext in getattr(program, "externs", ()) or ())
    # issues #3122/#3128: which declarations are boundary crossings, recoverable
    # from the lowered call node (the `emit` marker is gone in value position).
    model.emission_externs = frozenset(
        ext.name for ext in getattr(program, "externs", ()) or ()
        if getattr(ext, "classification", None) == "emission")
    model.service_emissions = {
        svc.name: frozenset(
            method.name for method in svc.methods.values()
            if getattr(method, "emission", False))
        for svc in getattr(program, "services", ()) or ()
    }

    # item 472: the validated retention policies, and the ONE instant every
    # deadline in this program is compared against. Both are read once, here, so
    # a program is never checked against two clock readings and a malformed
    # policy is refused before any refusal could quote it. Free and empty for a
    # program that declares no `retention` block.
    model.retention_policies = _retention.policies(program, program.filename)
    if model.retention_policies:
        model.retention_as_of = _retention.evaluation_instant()

    def _retention_policy_for(type_str, name: str, line: int):
        """The policy a `Retained[T, <policy>]` parameter or return names, or
        None when the declaration carries no retention qualifier.

        Refuses a qualifier with no policy argument and one naming a policy the
        program does not declare. Both are refusals rather than shrugs: a
        `Retained[T]` whose policy cannot be resolved is an annotation nothing
        enforces, and shipping one would put a retention guarantee in the
        language that the checker does not honour."""
        label = retained_policy(type_str)
        if label is None:
            return None
        return _resolve_policy_label(label, model.retention_policies,
                                     program.filename, name, line)

    def _note_params(name: str, typed_params, line: int = 0) -> set:
        """`typed_params` is a list of (index, type_string, setter). Records
        sink/untrusted params and strips the qualifier via `setter`.

        Returns the indices declared `Secret[T]`, so the caller can stamp them
        on the DECLARATION (`decl.secret_params`) as well as in the model. The
        model is keyed by operation name and is consumed by the flow walk; the
        stamp survives into the IR, which is the only channel by which a runtime
        can learn that an argument position is confidential — the qualifier
        itself is stripped here, so nothing downstream can re-derive it."""
        secret_indices: set = set()
        for index, type_str, setter in typed_params:
            qual = top_qualifier(type_str)
            if qual == "Trusted":
                model.sinks.setdefault(name, {})[index] = strip_qualifiers(type_str)
            elif qual == "Untrusted":
                model.untrusted_params.setdefault(name, {})[index] = _origin_of(())
            elif qual == "Secret":
                # ...and, INSIDE the implementing body, the parameter still
                # carries `confidential`. The declaration admits the crossing TO
                # the receiver, never onward disclosure. Kept on the OUTERMOST
                # qualifier alone: this one is a refusal input, and widening it
                # would newly reject programs that compile today.
                model.confidential_params.setdefault(
                    name, {})[index] = CONFIDENTIAL_ORIGIN
            elif qual == "Retained":
                # item 472: the parameter carries a retention fact, which the
                # body has to see for the same reason a `Secret[T]` parameter
                # does - otherwise the receiver's own body launders its own
                # argument. `_retention_policy_for` refuses an unresolvable
                # policy, so an admitted program's every retention origin
                # names a policy the program declares.
                _policy = _retention_policy_for(type_str, name, line)
                model.retained_params.setdefault(name, {})[index] = (
                    _retention.origin_for(_policy.name))
            if mentions_secret(type_str):
                # item 256 Slice 3: a declared `Secret[T]` receiver (§7b). A
                # `confidential` value is ADMITTED here and refused everywhere
                # else — the dual of a `Trusted[T]` sink, on a disjoint origin.
                # `mentions_secret`, not `top_qualifier`: a parameter that takes
                # the confidential payload inside a container is receiving the
                # same bytes, and the recorder that reads the surviving stamp
                # redacts the ARGUMENT, so the container is what it must name.
                # Admission-only, so widening it can never refuse a program that
                # compiles today.
                model.secret_receivers.setdefault(name, set()).add(index)
                secret_indices.add(index)
            clean = strip_qualifiers(type_str)
            if clean != type_str:
                setter(clean)
        return secret_indices

    # Every module-level callable's DECLARED parameter types, captured before
    # the sweep below strips the qualifiers off them. An extern's `undo` names a
    # module-level declaration (a `fn` or another extern — `_check_extern_undo`
    # refuses anything else), so its declared parameters are readable here, and
    # reading them is what lets a declaration that puts the `Secret[...]` on the
    # RECEIVING side mint the same marking as one that puts it on the return.
    _declared_params: dict[str, list] = {}
    for _decl in (*getattr(program, "externs", ()),
                  *getattr(program, "fn_decls", ())):
        _declared_params[_decl.name] = [p.type for p in _decl.params]

    # externs: an `Untrusted[T]` return is a taint source; a `Trusted[T]` param
    # is a sink; both are stripped to their base type.
    for ext in getattr(program, "externs", ()):
        ret_qual = source_qualifier(ext.returns)
        if ret_qual == "Untrusted":
            model.sources[ext.name] = _origin_of(ext.capabilities)
        elif ret_qual == "Secret":
            # item 256 Slice 3: a `Secret[T]` return mints the `confidential`
            # origin where the value enters the value world (§7a) — the payment
            # token an emission hands back. DISJOINT from `secret`: the bound-key
            # override at the bottom of this loop can still stamp `secret` for a
            # bound emission cap, but the two never collapse onto one token.
            model.sources[ext.name] = CONFIDENTIAL_ORIGIN
        _also = _also_origins(ext.returns, ext.capabilities)
        if _also:
            model.source_also[ext.name] = _also
        # The stamp the IR carries into the runtime (item 421 F6). `ext.returns`
        # is stripped a few lines below, so this attribute is the only surviving
        # record that the RETURN position is confidential (the return-side
        # counterpart of `secret_params`). A backend reads it off the IR to
        # register the produced value at its origin, which is what lets a sink
        # with no positional marking of its own (the host trace an operator
        # console prints, the durable WAL an inverse's referent is written to)
        # scrub it.
        #
        # `mentions_secret`, not `top_qualifier`: a declaration that hands the
        # confidential payload back inside a type constructor — the shape a
        # fallible lease has to use, `Result[Secret[Str], Str]` — produces the
        # very same bytes, and stamping only the unwrapped spelling left every
        # fallible secret-returning crossing unmarked at its origin.
        if mentions_secret(ext.returns):
            ext.secret_return = True
        # ...and, narrower, whether the WITNESS position specifically is
        # confidential. A witnessed extern's durable discharge-descriptor
        # records the Ok witness as the inverse's referent argument, so this is
        # the flag a WAL writer reads to keep a leased credential off disk.
        # Two spellings say so, and both have to be read: the extern's own
        # return (`Result[Secret[W], E]`, above) and the declared inverse's
        # receiving parameter (`undo release(lease: Secret[Str])`), which the
        # checker accepts and which an extern's own return type cannot see.
        if (secret_witness_position(ext.returns)
                or witness_receiver_position(ext, _declared_params)):
            ext.secret_witness = True
        # item 472: a `Retained[T, <policy>]` RETURN mints the retention origin
        # where the value enters the value world, the shape a `Secret[T]` return
        # uses. Recorded BEFORE the parameter sweep strips the qualifier off it.
        _ret_policy = _retention_policy_for(ext.returns, ext.name, ext.line)
        if _ret_policy is not None:
            model.sources[ext.name] = _retention.origin_for(_ret_policy.name)
        # item 472, prerequisite 1: the persistence sinks, derived from the
        # crossing's DECLARED capability scope. `db`/`fs`/`store`/... means
        # durable storage, so a value that reaches here outlives the process.
        _persist = _retention.persistence_sink_of(ext.capabilities)
        if _persist is not None:
            model.persistence_sinks[ext.name] = _persist
        # item 514: the model crossings, derived from the crossing's DECLARED
        # capability scope exactly as the persistence sinks above are. A
        # `model.*` grant means the argument becomes a prompt, so the origin
        # ceiling of the action that reaches here applies to it.
        _model_cap = _model_crossing_of(ext.capabilities)
        if _model_cap is not None:
            model.model_crossings[ext.name] = _model_cap
        # issue #2695: the `derives <class> of <param>` clause, validated BEFORE
        # the parameter sweep strips the `Retained[T, <policy>]` spelling off the
        # source parameter. The crossing's RESULT is the derivative: the call
        # site ADDS `Derivation.origin` (a retention origin under the source
        # parameter's policy, with the declaration appended) to whatever
        # provenance the result already carries, so the persistence refusal
        # follows the value at every sink and names the derivation there. It is
        # deliberately NOT put in `model.sources`: that map REPLACES a result's
        # origin set, which would drop the `Untrusted`/`Secret`/`Trusted`
        # provenance a return qualifier minted for the same callable and launder
        # G9 / G-SECRET-FLOW (retention is orthogonal, not exclusive).
        _derivation = _derivation_of(ext, model.retention_policies,
                                     program.filename)
        if _derivation is not None:
            model.derivations[ext.name] = _derivation
        params = []
        for i, p in enumerate(ext.params):
            params.append((i, p.type, _fnparam_setter(p)))
        ext.secret_params = frozenset(_note_params(ext.name, params, ext.line))
        # item 472: the DECLARATION-level retention refusal. A crossing that
        # declares it persists a `Retained[T, P]` value is refused outright once
        # P's deadline has passed at this compile's evaluation instant, whether
        # or not any call site exists: the declaration alone says that admitting
        # this program admits writing past-deadline data to durable storage.
        # A declared legal hold overrides the deadline (`RetentionPolicy.expired`
        # applies it), which is what a legal hold is for.
        if _persist is not None and model.retention_as_of is not None:
            for _i, _p in enumerate(ext.params):
                _pol = model.retention_policies.get(_retention.policy_of_origin(
                    (model.retained_params.get(ext.name) or {}).get(_i)) or "")
                if _pol is not None and _pol.expired(model.retention_as_of):
                    _refuse_retention_declaration(
                        program.filename, ext, _i, _pol, _persist,
                        model.retention_as_of, model.derivations.get(ext.name))
        # Slice D (D1/D3): derive sinks and sources from the crossing's declared
        # capability scope, under strict mode, for any parameter/return the author
        # left unqualified. Additive to the annotated surface above — an already
        # `Trusted[T]`/`Untrusted[T]` slot keeps its annotation.
        if taint_strict and getattr(ext, "classification", None) == "emission":
            if _sink_of(ext.capabilities) is not None:
                for i, p in enumerate(ext.params):
                    model.sinks.setdefault(ext.name, {}).setdefault(i, p.type)
            if ext.capabilities:
                origin = _origin_of(ext.capabilities)
                if origin in _SOURCE_CLASS_SCOPES and ext.name not in model.sources:
                    model.sources[ext.name] = origin
        # item 256 (4a.1): a bound emission's return is minted `secret`,
        # unconditionally and overriding any `Untrusted[T]`/derived source. The
        # bound key is the one origin whose containment is not opt-in; matching is
        # by the DECLARED capability token (an emission with no scope names itself),
        # resolved at emit, never a runtime label (A6).
        if secret_caps and ext.classification == "emission":
            ext_caps = ext.capabilities or (ext.name,)
            if any(cap in secret_caps for cap in ext_caps):
                model.sources[ext.name] = SECRET_ORIGIN
        if ext.name in model.sinks:
            model.sink_kind[ext.name] = _sink_kind_for(ext.name, ext.capabilities)
        ext.returns = strip_qualifiers(ext.returns)

    # top-level fns: a `verified fn` returning `Trusted[...]` is a checked-parser
    # declassifier; a `Trusted[T]` param is a sink; qualifiers are stripped.
    for fn in getattr(program, "fn_decls", ()):
        if getattr(fn, "verified", False) and _mentions_trusted(fn.returns):
            model.declassifiers.add(fn.name)
        endorse_origins = getattr(fn, "endorse_origins", frozenset())
        if endorse_origins:
            model.declared_endorse[fn.name] = frozenset(endorse_origins)
        # issue #2695: the `derives <class> of <param>` clause, read before the
        # parameter sweep strips the `Retained[T, <policy>]` spelling off the
        # source parameter. A call to the fn ADDS `Derivation.origin` to the
        # result the body's own signature minted, so a result the flow would not
        # otherwise carry the retention fact to (a body that reads the record
        # through an opaque host call, say) is still retained, and a body that
        # DOES carry untrusted provenance keeps it: the derivation adds a
        # retention fact, it never replaces another one.
        _derivation = _derivation_of(fn, model.retention_policies,
                                     program.filename)
        if _derivation is not None:
            model.derivations[fn.name] = _derivation
        params = []
        for i, p in enumerate(fn.params):
            params.append((i, p.type, _fnparam_setter(p)))
        fn.secret_params = frozenset(
            _note_params(fn.name, params, getattr(fn, 'line', 0)))
        if fn.name in model.sinks:
            model.sink_kind[fn.name] = _sink_kind_for(fn.name, ())
        fn.returns = strip_qualifiers(fn.returns)

    # The operations THIS unit implements. A provide body reaches the call site on
    # its own and names the finer origin class than the declaration can (the body
    # that forwards `read_file` knows `fs`; the declaration only knows
    # `Untrusted`), so the declared-return source mint below stands aside wherever
    # one exists and leaves the body's answer standing. The declaration is the
    # mint of last resort: for the operation nothing in the unit implements — the
    # interface-only carrier a caller holds across a unit boundary (item 426 §5).
    # Keyed by operation name alone, because `model.sources` and the call-site
    # resolution are both keyed that way; skipping on any implemented name is the
    # conservative direction, and the interface-only shape has no body here at all.
    from .parser import ProvideStmt as _ProvideStmt
    provided_here = {
        m.name
        for comp in getattr(program, "components", ()) or ()
        for step in (getattr(comp, "body", ()) or ())
        if isinstance(step, _ProvideStmt)
        for m in step.methods
    }

    # service methods: a `Trusted[T]` param is a sink reachable through a
    # required key; qualifiers are stripped from the (name, type) tuples.
    for svc in getattr(program, "services", ()):
        for method in svc.methods.values():
            # item 457: a `route` clause makes the operation reachable over HTTP,
            # so every one of its parameters IS a request value. The clause binds
            # the WHOLE parameter list — a path placeholder, a `Bearer` from the
            # `Authorization` header, a `Request`, the query string, or the one
            # body record — so the inbound stamp covers every index. The origin is
            # `input`, the lattice's class for an inbound crossing that declares no
            # scope (`_origin_of`), which is exactly what a routed request is: the
            # compiler declaring `Untrusted[...]` on the author's behalf, the twin
            # of the `emission[web]` return the outbound half mints (D-424c.9).
            # Without it a routed handler could hand a raw request value to a G9
            # sink with no `endorse`, because the qualifier strip leaves the bare
            # type and the flow walk is the only thing standing between the wire
            # and the sink. Keyed by the operation name like the qualifier arms
            # below, so the provide method implementing it resolves to the same
            # key and sees the origins in its own body.
            routed = bool(getattr(method, "route", None))
            endorse_origins = getattr(method, "endorse_origins", frozenset())
            if endorse_origins:
                # keyed by the operation name — a provide method implementing it
                # resolves to the same key (see `_callables`), so the method
                # inherits the operation's declared declassification rights.
                model.declared_endorse[method.name] = frozenset(endorse_origins)
            new_params = []
            secret_indices: set = set()
            trusted_indices: set = set()
            untrusted_indices: set = set()
            for i, (pname, ptype) in enumerate(method.params):
                qual = top_qualifier(ptype)
                clean = strip_qualifiers(ptype)
                if qual == "Trusted":
                    model.sinks.setdefault(method.name, {})[i] = clean
                    model.sink_kind[method.name] = _sink_kind_for(method.name, ())
                    trusted_indices.add(i)
                elif qual == "Untrusted":
                    model.untrusted_params.setdefault(method.name, {})[i] = "input"
                    untrusted_indices.add(i)
                elif qual == "Secret":
                    # the INSIDE half: the provide method implementing this
                    # operation sees the parameter as a `confidential` value, so
                    # disclosing it from the body is refused exactly as a call-site
                    # flow is. Without this the receiver body launders the
                    # qualifier away and is a universal declassifier. Kept on the
                    # OUTERMOST qualifier alone — a refusal input, see
                    # `mentions_secret`.
                    model.confidential_params.setdefault(
                        method.name, {})[i] = CONFIDENTIAL_ORIGIN
                elif qual == "Retained":
                    # item 472, the same INSIDE half: the provide method
                    # implementing this operation sees the parameter as a
                    # retained value, so persisting it past the deadline from
                    # the body is refused exactly as a call-site flow is.
                    _pol = _retention_policy_for(
                        ptype, method.name, getattr(method, "line", svc.line))
                    model.retained_params.setdefault(
                        method.name, {})[i] = _retention.origin_for(_pol.name)
                if mentions_secret(ptype):
                    # item 256 Slice 3: a `Secret[T]` service-operation parameter
                    # is a declared disclosure receiver — the ONE crossing that
                    # admits a `confidential` value (§7b). Keyed by the operation
                    # name, so an `emit s.take(x)` call site resolves to it.
                    # `mentions_secret` so a payload wrapped in a container is
                    # marked at the same crossing (admission-only; see there).
                    model.secret_receivers.setdefault(method.name, set()).add(i)
                    secret_indices.add(i)
                if routed:
                    # a declared qualifier states what the value IS, so it keeps
                    # its own label; the route is what makes it reachable, and it
                    # is what an `endorse[input]` on the handler clears.
                    model.untrusted_params.setdefault(
                        method.name, {}).setdefault(i, "input")
                new_params.append((pname, clean))
            method.params = new_params
            # The stamp the IR carries into the runtime. `method.params` above no
            # longer mentions `Secret[...]`, so this is the ONLY surviving record
            # that position `i` is a declared disclosure receiver — the recorder
            # reads it to decide what a crossing's argument may look like once it
            # is written to the WAL or handed to an MCP client.
            method.secret_params = frozenset(secret_indices)
            # Issue #1937: the same for `Trusted[T]` (a sink) and `Untrusted[T]`
            # parameters and for an `Untrusted[T]`/`Secret[T]` return. The
            # qualifiers are stripped below, so these stamps are what the IR
            # carries. A unit compiled against this composition as a manifest
            # reaches the operation only through the IR (`fold_ambient_
            # composition`), and without them it read the operation as clean.
            method.trusted_params = frozenset(trusted_indices)
            method.untrusted_params = frozenset(untrusted_indices)
            # Read with `source_qualifier` (issue #3192), so a manifest consumer
            # mints from `Result[Untrusted[T], E]` / `Opt[Secret[T]]` exactly
            # as a unit holding the declaration does.
            method.returns_qualifier = source_qualifier(method.returns)
            # Issue #3238: the primary alone loses the other qualifier of a
            # return that holds both (`Result[Untrusted[T], Secret[E]]`), so
            # the full set rides beside it. Only a return that holds more than
            # one stamps it; a single-qualifier return is unchanged.
            _quals = source_qualifiers(method.returns)
            method.returns_qualifiers = _quals if len(_quals) > 1 else ()
            # Slice D (D1/D3): a shell/exec/terminal-scoped service operation is a
            # derived sink under strict mode, exactly as an extern is — a granted
            # tool surface annotates nothing yet still refuses untrusted input.
            # item 514: a `model.*`-scoped service operation is a model crossing
            # too, and NOT only under strict mode - an `emit llm.complete(x)`
            # against a declared model capability is the crossing this item
            # exists for, whether or not the author opted into the derived-sink
            # tier. Keyed by the operation name, so a call site resolves to it
            # the way `secret_receivers` does.
            _mcap = _model_crossing_of(getattr(method, "capabilities", None))
            if _mcap is not None:
                model.model_crossings.setdefault(method.name, _mcap)
            if taint_strict and getattr(method, "emission", False) \
                    and _sink_of(getattr(method, "capabilities", None)) is not None:
                for i, (pname, ptype) in enumerate(new_params):
                    model.sinks.setdefault(method.name, {}).setdefault(i, ptype)
                model.sink_kind.setdefault(
                    method.name,
                    _sink_kind_for(method.name, getattr(method, "capabilities", None)))
            # The return half of the same rule, and the direct analogue of the
            # extern mint above: a declared `Untrusted[T]`/`Secret[T]` return is
            # a source at the OPERATION whenever the unit does not implement it,
            # because there the declaration is the only thing a caller is
            # guaranteed to hold. The interface on its own — the row item 426
            # section 5 exchanges, and all a caller ever sees for a component that
            # lives in another unit — minted nothing, so the declared qualifier was
            # silently discarded and the operation read as public to every sink
            # downstream of it. Where the unit DOES implement the operation the
            # body already answers (see `provided_here`), with a finer origin.
            # Read with `source_qualifier`, exactly as the extern source mint
            # is: a qualifier inside a container (`Result[Secret[T], E]`,
            # `Opt[Untrusted[T]]`) mints the same origin as the outermost
            # spelling (issue #3192).
            if method.name not in model.sources \
                    and method.name not in provided_here:
                ret_qual = source_qualifier(method.returns)
                if ret_qual is None:
                    ret_qual = top_qualifier(method.returns)
                if ret_qual == "Untrusted":
                    model.sources[method.name] = _origin_of(
                        getattr(method, "capabilities", None))
                elif ret_qual == "Secret":
                    model.sources[method.name] = CONFIDENTIAL_ORIGIN
                _also = _also_origins(method.returns,
                                      getattr(method, "capabilities", None))
                if _also:
                    model.source_also[method.name] = _also
                if ret_qual == "Retained":
                    # item 472: the interface-only carrier of a retained value.
                    # Same rule, same position as the two above.
                    _rpol = _retention_policy_for(
                        method.returns, method.name,
                        getattr(method, "line", svc.line))
                    model.sources[method.name] = _retention.origin_for(
                        _rpol.name)
            method.returns = strip_qualifiers(method.returns)

    # component config fields: a `Secret[T]` field is a declared confidential
    # INPUT. The qualifier is stripped exactly as everywhere else — before this,
    # `Secret[Str]` reached the base checker as an opaque type name, so the field
    # matched no `_TYPES` entry and could not even take a `Str` default — and the
    # flag it leaves behind is what the emitted `ConfigSchema` reads to keep the
    # value out of the run log and the `revl_load` MCP response (item 256 Slice 3,
    # §7b). Byte-identical for a field with no qualifier.
    for comp in getattr(program, "components", ()):
        # issues #3122/#3128: the component's `requires` bindings, as the lowered
        # call node's `target: req` key resolves to a service declaration. Read
        # here because the flow walk sees the lowered body only, where the key is
        # a string and the service it names is not otherwise recoverable.
        requires = getattr(comp, "requires", ()) or ()
        if requires:
            model.component_requires[comp.name] = {
                local: service for (local, service, _line) in requires}
        for stmt in getattr(comp, "body", ()) or ():
            if (type(stmt).__name__ == "HandoffStmt"
                    and mentions_secret(getattr(stmt, "state_type", None))):
                model.secret_handoff.add(comp.name)
        confidential_fields: set = set()
        for cfield in getattr(comp, "config", ()) or ():
            # `mentions_secret`, not `top_qualifier`: a config field that holds
            # its credential inside a container (`Opt[Secret[Str]]`, the shape an
            # optional API key takes) carries the same bytes into the run log and
            # the `revl_load` MCP response, so it earns the same stamp.
            if mentions_secret(cfield.type):
                cfield.secret = True
                _warn_on_literal_secret_default(comp, cfield)
                # ... and record it in the MODEL, so the flow walk mints
                # `confidential` on a `config.<field>` read. The emitters read
                # `cfield.secret`; the checker reads this. Both come off the one
                # declaration, so they cannot drift apart.
                confidential_fields.add(cfield.name)
            clean = strip_qualifiers(cfield.type)
            if clean != cfield.type:
                cfield.type = clean
        if confidential_fields:
            model.secret_config[comp.name] = frozenset(confidential_fields)

    return model


def fold_ambient_composition(model: TaintModel, ambient_services,
                             taint_strict: bool = False) -> None:
    """Fold the AMBIENT composition's service operations into an already-built
    `TaintModel`, so a crossing's derived sink/source class is PRESERVED across
    the manifest/composition boundary.

    A per-turn source (item 330's `admit`, and `revl_load`/`revl_swap` with a
    running manifest) is compiled against `manifest=<running IR>`: the running
    composition's services are ambient — in scope without redeclaration — while
    their PROVIDER BODIES live in the running components and are NOT in the turn's
    program. `extract_and_normalize` reads only the turn's own declarations, so a
    crossing the turn reaches purely through an ambient service operation
    (`emit sh.exec(emit fs.read(p))`) contributed no sink and no source: the
    model came back empty, `TaintModel.active` was false, and the flow walk was
    skipped entirely. That is a G9 laundering across the boundary — an untrusted
    `fs`/`web`/`net`/… value piped into a `shell`/`exec`/`terminal` sink, admitted
    even under `taint_strict`.

    The ambient IR retains each operation's `emission` flag and its
    `capabilities`, which is exactly what the Slice-D derived-class rule reads, so
    the boundary reconstructs the SAME sink/source classes the operation would
    carry in-composition. A turn that only forwards to a granted provider is thus
    judged against the provider's real capability surface rather than a stripped
    one. Keyed by operation name, exactly as the in-program service loop above and
    as the flow walk's call-site lookup (`_callee_name` returns the method name).

    The DECLARED qualifiers come first and bind always: the IR keeps each
    operation's `Trusted[T]`/`Untrusted[T]` parameters and its `Untrusted[T]`/
    `Secret[T]` return as stamps beside the stripped types (issue #1937), and
    `_fold_declared_qualifiers` reads them back. The DERIVED (capability-scoped)
    classes are folded only under `taint_strict`, which the profile that admits
    an untrusted author (`AdmissionProfile.untrusted_author`) always sets.

    `setdefault` throughout: a name the turn's own declarations already classified
    keeps that classification (the turn's extraction ran first), so re-declaring a
    service in the turn never loosens what the ambient surface contributes.
    """
    _fold_declared_qualifiers(model, ambient_services)
    if not taint_strict:
        return
    for svc in (ambient_services or {}).values():
        for method in getattr(svc, "methods", {}).values():
            if not getattr(method, "emission", False):
                continue
            caps = getattr(method, "capabilities", None)
            # a shell / exec / terminal / policy-scoped operation is a derived
            # SINK on every parameter (injected authority must not receive an
            # untrusted value) — the ambient sibling of the extern rule.
            if _sink_of(caps) is not None:
                for i, (_pname, ptype) in enumerate(method.params):
                    model.sinks.setdefault(method.name, {}).setdefault(i, ptype)
                model.sink_kind.setdefault(
                    method.name, _sink_kind_for(method.name, caps))
            # a web / net / fs / model / input-scoped emission mints its coarse
            # origin on its RETURN — the source the turn cannot otherwise see,
            # because the provider body that reaches the real source extern is not
            # in the turn's program.
            if caps and method.returns is not None:
                origin = _origin_of(caps)
                if origin in _SOURCE_CLASS_SCOPES \
                        and method.name not in model.sources:
                    model.sources[method.name] = origin


def _fold_declared_qualifiers(model: TaintModel, ambient_services) -> None:
    """The DECLARED qualifiers of the ambient composition's service operations,
    folded into the turn's model whatever the turn's own declaration says
    (issue #1937).

    `extract_and_normalize` strips `Untrusted[T]`/`Trusted[T]` from a service
    signature before lowering, and stamps what it stripped on the declaration
    (`trusted_params`, `untrusted_params`, `returns_qualifier`), which the IR
    carries as `trusted`/`untrusted` on a parameter and `returns_qualifier` on
    the operation. A unit compiled against a running manifest reaches those
    operations only through that IR, so this is the one place their taint can
    come back. Unlike the derived classes below, a declared qualifier is a
    statement about the value and binds with or without `taint_strict`: an
    `Untrusted[Str]` return is a source, and a `Trusted[T]` parameter is a
    sink, for every caller.

    `setdefault` throughout, so a classification the turn's own declarations
    already made is kept. A turn that redeclares the service without the
    qualifier made none, so the running composition's declaration still
    stands: a consumer cannot clean a provider's data by declaring its type
    plain."""
    for svc in (ambient_services or {}).values():
        for method in getattr(svc, "methods", {}).values():
            name = method.name
            caps = getattr(method, "capabilities", None)
            qual = getattr(method, "returns_qualifier", None)
            if qual == "Untrusted":
                model.sources.setdefault(name, _origin_of(caps))
            elif qual == "Secret":
                model.sources.setdefault(name, CONFIDENTIAL_ORIGIN)
            # Issue #3238: every further qualifier the return holds mints its
            # origin beside the primary one, as `_also_origins` does for a unit
            # holding the declaration. A stamp that names only the primary
            # (an older IR) reads exactly as before.
            _also = frozenset(
                _origin_of(caps) if q == "Untrusted" else CONFIDENTIAL_ORIGIN
                for q in (getattr(method, "returns_qualifiers", ()) or ())
                if q in ("Untrusted", "Secret") and q != qual)
            if _also and name in model.sources:
                model.source_also[name] = (
                    model.source_also.get(name, frozenset()) | _also)
            params = list(getattr(method, "params", ()) or ())
            for i in sorted(getattr(method, "trusted_params", ()) or ()):
                ptype = params[i][1] if i < len(params) else None
                model.sinks.setdefault(name, {}).setdefault(i, ptype)
                model.sink_kind.setdefault(name, _sink_kind_for(name, ()))
            for i in sorted(getattr(method, "untrusted_params", ()) or ()):
                model.untrusted_params.setdefault(name, {}).setdefault(i, "input")


def _warn_on_literal_secret_default(comp, cfield) -> None:
    """Warn when a `Secret[T]` config field's default is a literal (issue #192).

    A WARNING, never a refusal. The repo's own leak canaries put a real value
    in place precisely so a test can detect it downstream, and refusing would
    break the fixtures that prove the redaction works. What is wrong here is a
    reader's belief, not the compiler's behaviour, so the repair is a sentence
    that says what `Secret[T]` does and does not cover, plus the name of the
    form that has no value to leak.

    `= null` is not reported. The parser lowers `null` to `None`, which is
    indistinguishable from "no default at all" by the time it reaches here,
    and it is not a credential either way.
    """
    default = getattr(cfield, "default", None)
    if default is None:
        return
    where = f"{getattr(comp, 'name', '?')}.{cfield.name}"
    warnings.warn(
        f"config field `{where}` (line {cfield.line}) is declared "
        f"`{cfield.type}` and carries a literal default. `Secret[T]` does NOT "
        f"keep that literal out of the compiled artifact: a default is source "
        f"the author wrote, so it lowers into the IR's config entry and into "
        f"the emitted ConfigSchema verbatim, with the `secret` marking beside "
        f"it rather than in place of it. What the marking buys is REDACTION "
        f"at the boundaries it reaches - the run trace, WAL records, seam "
        f"failure text, approval tickets - not absence from the build output. "
        f"For a value that is in neither the source nor the IR, declare "
        f"`secret {cfield.name} for <capability>` and let the runtime resolve "
        f"it into the bound capability's extern bodies (item 256); leave this "
        f"field's value to be supplied at load time. A literal default here is "
        f"legitimate for a test canary, which is why this is a warning.",
        LiteralSecretDefaultWarning, stacklevel=2)


def _fnparam_setter(param):
    def setter(value):
        param.type = value
    return setter


# --------------------------------------------------------------- the flow walk

# A parameter marker (Slice B). During interprocedural inference each parameter
# of a callable is seeded with a symbolic origin `\x00p<i>` so the walk can read
# off which parameters reach the return value or a sink — the transfer function
# the signature fixed point iterates. The prefix is a NUL byte so it can never
# collide with a real origin label (`web`, `net`, ...) or a user type.
_PARAM_PREFIX = "\x00p"


def _param_marker(index: int) -> str:
    return f"{_PARAM_PREFIX}{index}"


# An ENDORSED parameter marker. `endorse[<origin>](v, ...)` returns a new value:
# `v` with `<origin>` cleared. During inference the result therefore carries
# `\x00e<i>\x00<origins>` in place of the plain marker `\x00p<i>` its operand
# carried: "parameter i, as seen through endorses that cleared these origins".
# The plain marker stays on the parameter itself and on everything else derived
# from it, so a body that endorses a parameter and then returns the parameter
# is told apart from a body that returns the endorse result.
_ENDORSED_PREFIX = "\x00e"


def _endorsed_marker(index: int, cleared) -> str:
    return "\x00".join([f"{_ENDORSED_PREFIX}{index}", *sorted(cleared)])


def _endorsed_parts(origin: str) -> tuple | None:
    """`(parameter index, cleared origins)` behind an endorsed marker, or None."""
    if isinstance(origin, str) and origin.startswith(_ENDORSED_PREFIX):
        index, *cleared = origin[len(_ENDORSED_PREFIX):].split("\x00")
        return int(index), frozenset(cleared)
    return None


# A SEED marker. A parameter declared `Untrusted[T]` / `Secret[T]` /
# `Retained[T, P]` carries that qualifier's origin inside its own body. During
# inference the origin rides as `\x00s<i>\x00<origin>`, "the origin parameter
# i's declaration seeds", and not as the bare origin: a body that mints the
# SAME origin itself (a source it calls) then holds two different things, and
# an `endorse` of a value joining them can drop the parameter's seed with the
# parameter and keep what the body minted. The seed becomes the bare origin
# again where the signature is read off the return (`_resolve_seeds`).
_SEED_PREFIX = "\x00s"


def _seed_marker(index: int, origin: str) -> str:
    return f"{_SEED_PREFIX}{index}\x00{origin}"


def _seed_parts(origin: str) -> tuple | None:
    """`(parameter index, seeded origin)` behind a seed marker, or None."""
    if isinstance(origin, str) and origin.startswith(_SEED_PREFIX):
        index, _, seeded = origin[len(_SEED_PREFIX):].partition("\x00")
        return int(index), seeded
    return None


def _param_index(origin: str) -> int | None:
    """The parameter index behind a marker origin (plain, endorsed or seed), or
    None for a real origin. Every reach other than the return (a sink, a
    persistence sink, a model crossing, a declassifier) reads them alike."""
    if isinstance(origin, str) and origin.startswith(_PARAM_PREFIX):
        return int(origin[len(_PARAM_PREFIX):])
    parts = _endorsed_parts(origin) or _seed_parts(origin)
    return parts[0] if parts is not None else None


@dataclass(frozen=True)
class Taint:
    """A value's taint: the set of origin labels it carries (bottom `{}` =
    trusted), plus the shortest naming chain behind it, for the diagnostic.

    `fields` gives per-field taint for a record value (Slice B, field-granular
    reads): a field read takes the field's own taint, not the record join, so a
    clean field of a partly-untrusted record stays clean. It is empty for every
    non-record value, and is dropped on `_join` (a joined value is no longer a
    known record shape), so the record's `origins` union remains the sound
    over-approximation whenever the field structure is lost.

    `branch` names, per origin, the branch condition that origin arrived
    through when it arrived ONLY that way (issue #3840): the value was chosen
    by a branch whose condition read the origin, and no part of the value was
    computed from it. It is diagnostic only. An origin in `branch` is in
    `origins` like any other and is refused at the same sinks; the note is what
    lets the refusal name the condition. An origin that also flows directly is
    not listed."""

    origins: frozenset = frozenset()
    via: tuple = ()
    fields: dict = field(default_factory=dict)
    branch: dict = field(default_factory=dict)

    @property
    def dirty(self) -> bool:
        return bool(self.origins)


CLEAN = Taint()

# item 256: the origin a capability-bound secret carries. Disjoint from every
# other origin and from the section-7 `confidential` qualifier, so no sink and no
# declassifier that admits another origin can admit this one. It is never a
# parameter marker, so a plain membership test finds it in any joined origin set.
SECRET_ORIGIN = "secret"

# item 256 Slice 3: the origin a `Secret[T]` value carries. DISJOINT from
# `secret` (the bound key) and from every 249 provenance origin. Its policy is
# the opposite of `secret`'s total refusal: a `confidential` value IS admitted at
# a declared `Secret[T]` receiver (§7b) and IS declassifiable at a declared
# `endorse[confidential]` (§7c). Keeping the two on disjoint strings is exactly
# what makes the permissive receiver rule unreachable by a bound key and the
# no-declassifier bound-key rule unreachable by a `Secret[T]` value.
CONFIDENTIAL_ORIGIN = "confidential"

# item 472: the retention origins a taint carries, as policy names. A retention
# origin is a fact about how long a value may be KEPT; it is not a provenance
# fact, so it deliberately does not participate in the G9 authority rule (see
# `_authority_dirty`).


def _retention_origins(t) -> list:
    """The policy names behind a value's retention origins, sorted."""
    return sorted(
        name for name in (_retention.policy_of_origin(o) for o in t.origins)
        if name is not None)


def _authority_dirty(t) -> bool:
    """Whether a value carries any origin the AUTHORITY rule (G9) is about.

    A value whose only origins are retention origins is not untrusted: item 472
    adds a time-and-residence dimension, orthogonal to 249's provenance
    dimension, and collapsing them would make a `Retained[Str, P]` value refused
    at every `Trusted[T]` sink for a reason that has nothing to do with trust.
    A value that is BOTH untrusted and retained keeps its untrusted origin here
    and is still refused, so the filter never admits an authority flow."""
    return any(_retention.policy_of_origin(o) is None for o in t.origins)


def _carries_secret(t: Taint) -> bool:
    """Whether a value's origin set carries the bound-secret origin (item 256),
    directly or through a record/variant/generic join (`_join`/`_union_children`
    thread it into the container's origin union, so a nested secret is caught at
    whichever crossing the container reaches - 4a.2 kind 5)."""
    return SECRET_ORIGIN in t.origins


def _carries_confidential(t: Taint) -> bool:
    """Whether a value's origin set carries the `Secret[T]` `confidential` origin
    (item 256 Slice 3), directly or nested in a record/variant/generic (it rides
    the same value-graph joins as `secret`, so a generic round-trip or a nested
    field does NOT launder it — the A2 no-launder-through-generic case)."""
    return CONFIDENTIAL_ORIGIN in t.origins


def _join(a: Taint, b: Taint) -> Taint:
    """Set-union join (Decision 2). The `via` chain follows whichever side
    actually carries taint, so the message names a real tainting path. Field
    structure is not preserved across a join — only the origin union is."""
    if not a.origins:
        return b
    if not b.origins:
        return a
    via = a.via if len(a.via) <= len(b.via) else b.via
    branch: dict = {}
    if a.branch or b.branch:
        # an origin stays a branch-only origin only while NEITHER side carries
        # it directly (issue #3840)
        direct = ((a.origins - a.branch.keys())
                  | (b.origins - b.branch.keys()))
        for side in (a.branch, b.branch):
            for origin, note in side.items():
                if origin not in direct:
                    branch.setdefault(origin, note)
    return Taint(a.origins | b.origins, via, branch=branch)


def _resolve_seeds(t: Taint) -> Taint:
    """A body's return taint with each seed marker replaced by the origin it
    stands for, so the signature's `mints` reads a declared parameter origin
    that reached the return as the real origin it is."""
    if not any(_seed_parts(o) is not None for o in t.origins):
        return t
    origins: set = set()
    direct: set = set()
    branch: dict = {}
    for o in t.origins:
        parts = _seed_parts(o)
        real = parts[1] if parts is not None else o
        origins.add(real)
        note = t.branch.get(o)
        if note is None:
            direct.add(real)
        else:
            branch.setdefault(real, note)
    return Taint(frozenset(origins), t.via,
                 branch={o: n for o, n in branch.items() if o not in direct})


# issue #3840: how a branch condition is spelled in a refusal. The lowered IR
# carries no source text for a condition, so the note is rebuilt from the node:
# enough of the common shapes to read as what the author wrote, an ellipsis for
# the rest, and a length cap so a long condition cannot swamp the sentence.
_COND_TEXT_LIMIT = 60
_TRY_TEMP_RE = re.compile(r"^try_\d+$")
# the helper fn a `match` block arm is lifted into (`lower._lift_block_arm`
# names it); a generated name the author never wrote
_LIFTED_ARM_RE = re.compile(r"^match_arm_\d+$")


def _expr_text(node) -> str:
    """A short source-like spelling of a lowered expression, for a diagnostic."""
    if not isinstance(node, dict):
        return "..."
    kind = node.get("kind")
    if kind in ("var", "name"):
        return str(node.get("name") or node.get("id") or "...")
    if kind == "lit":
        value = node.get("value")
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, str):
            return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'
        return str(value)
    if kind == "bin":
        return (f"{_expr_text(node.get('left'))} {node.get('op')} "
                f"{_expr_text(node.get('right'))}")
    if kind == "un":
        return f"{node.get('op')}{_expr_text(node.get('operand'))}"
    if kind == "field":
        return f"{_expr_text(node.get('target'))}.{node.get('name')}"
    if kind == "config":
        return f"config.{node.get('field')}"
    if kind == "index":
        return (f"{_expr_text(node.get('target'))}"
                f"[{_expr_text(node.get('index'))}]")
    args = node.get("args")
    if isinstance(args, list) and kind in ("call", "builtin", "fn", "adt"):
        rendered = ", ".join(_expr_text(a) for a in args)
        target, method = node.get("target"), node.get("method")
        if isinstance(target, dict) and isinstance(method, str):
            return f"{_expr_text(target)}.{method}({rendered})"
        callee = node.get("callee")
        name = (_expr_text(callee) if isinstance(callee, dict)
                else node.get("name") or node.get("case"))
        if isinstance(name, str) and name:
            return f"{name}({rendered})"
    return "..."


def _cond_text(node) -> str:
    """`_expr_text`, capped; empty when nothing of the condition is nameable."""
    text = _expr_text(node)
    if not text.strip(". "):
        return ""
    if len(text) > _COND_TEXT_LIMIT:
        text = text[:_COND_TEXT_LIMIT - 3].rstrip() + "..."
    return text


# issue #3840: the state-world methods that only READ. Any other method called
# on a state world under a tainted branch is a write the branch decided, so the
# world takes the condition's taint. A short allowlist, because a world is a
# host object whose method set is open: an unknown method counts as a write.
_STATE_READ_METHODS = frozenset({
    "get", "has", "contains", "contains_key", "keys", "values", "items",
    "entries", "len", "length", "size", "count", "is_empty",
})


@dataclass
class _Signature:
    """The inferred taint signature of a callable (Slice B), the transfer
    function the interprocedural fixed point converges to. All three fields are
    monotone (grow-only) so the fixed point terminates over the finite lattice.

    * `flows_to_return`: parameter indices whose taint reaches the return value;
    * `mints`: concrete origins the body itself joins into the return (from the
      sources it calls) — flows even when every argument is clean;
    * `reaches_sink`: parameter index -> `(sink_name, sink_kind, via)`, the sinks
      an argument reaches transitively through any chain of calls, with the
      cross-body naming chain for the G9 diagnostic.
    * `persists_at`: parameter index -> `(sink_name, scope, via)`, the PERSISTENCE
      sinks an argument reaches the same way (item 472 follow-up). The retention
      sibling of `reaches_sink`, and the reason the G-RETAIN refusal does not stop
      at a service seam: a caller that hands a `Retained[T, P]` value to a service
      operation never names the sink, the PROVIDER's body does.
    * `endorsed`: parameter index -> the set of cleared-origin sets, one per way
      the parameter reaches the return ONLY as the result of a body-internal
      `endorse[<origin>]` (item 249, Finding 1). Origin-precise and
      value-precise: a call site subtracts a set from the concrete argument on
      that path alone, so `endorse[web]` on a `web` argument clears `web` while
      a `fs`/`secret`/... argument still launders through NOTHING, and a
      parameter that ALSO reaches the return unendorsed (it is in
      `flows_to_return`) contributes its whole taint. An endorse clears the
      value it returns, never the parameter it was given.
    """

    flows_to_return: set = field(default_factory=set)
    mints: set = field(default_factory=set)
    reaches_sink: dict = field(default_factory=dict)
    persists_at: dict = field(default_factory=dict)
    endorsed: dict = field(default_factory=dict)
    # item 514: parameter index -> `(crossing_name, capability, via)`, the MODEL
    # crossings an argument reaches transitively. The placement sibling of
    # `persists_at`, and the reason the origin ceiling does not stop at a helper
    # fn or a service seam: the action that carries the `route model` block is a
    # provide method, and the `model.*` crossing it is judged by is very often
    # one hop further in, inside a top-level fn or a provider body that names no
    # route of its own.
    models_at: dict = field(default_factory=dict)
    # issue #3113: parameter index -> `(declassifier_name, via)`, the verified-fn
    # parser declassifiers an argument reaches transitively. The declassifier
    # sibling of `persists_at`, and the reason the `secret` / `confidential`
    # refusal at a declassifier does not stop at a plain wrapper fn: the
    # declassifier returns CLEAN, so without this record the wrapper's signature
    # says its parameter goes nowhere and the caller's value comes back clean.
    declassifies_at: dict = field(default_factory=dict)
    # issue #3840: the IMPLICIT flow. A parameter read by a branch condition
    # decides which value the body returns, so it is in `flows_to_return` like
    # a parameter the value is computed from. These two fields only say HOW it
    # got there, for the diagnostic: `branch_notes` maps an origin (a parameter
    # marker, or a concrete origin the body mints) to the condition it was read
    # by, and `direct` holds the origins that ALSO reach the return as data. A
    # call site names the condition only for an origin with a note that is not
    # in `direct`. Neither is part of the fixed point's `changed` signal.
    branch_notes: dict = field(default_factory=dict)
    direct: set = field(default_factory=set)

    def branch_note(self, origin: str) -> str | None:
        """The condition `origin` reaches the return through, when a branch
        condition is the ONLY way it gets there."""
        if origin in self.direct:
            return None
        return self.branch_notes.get(origin)

    def note_return(self, return_taint: "Taint") -> None:
        """Record how each origin of one body walk's return taint got there."""
        for origin in return_taint.origins:
            note = return_taint.branch.get(origin)
            if note is None:
                self.direct.add(origin)
            else:
                self.branch_notes.setdefault(origin, note)

    def merge(self, flows: set, mints: set, sink_hits: dict,
              endorsed: dict | None = None,
              persistence_hits: dict | None = None,
              model_hits: dict | None = None,
              declassify_hits: dict | None = None) -> bool:
        """Fold one body-walk's findings in. Returns whether the monotone part
        (the parameter sets, the per-parameter endorsed paths, and the sink
        key set) grew — the fixed point's `changed` signal. A shorter `via` for an
        already-known sink refines the message in place WITHOUT signalling change,
        so via refinement cannot make the iteration oscillate."""
        changed = False
        if not flows <= self.flows_to_return:
            self.flows_to_return |= flows
            changed = True
        if not mints <= self.mints:
            self.mints |= mints
            changed = True
        for index, paths in (endorsed or {}).items():
            prev = self.endorsed.get(index, frozenset())
            grown = prev | frozenset(paths)
            if grown != prev:
                self.endorsed[index] = grown
                changed = True
        for index, hit in sink_hits.items():
            prev = self.reaches_sink.get(index)
            if prev is None:
                self.reaches_sink[index] = hit
                changed = True
            elif len(hit[2]) < len(prev[2]):
                self.reaches_sink[index] = hit  # shorter chain, not a growth
        for index, hit in (persistence_hits or {}).items():
            prev = self.persists_at.get(index)
            if prev is None:
                self.persists_at[index] = hit
                changed = True
            elif len(hit[2]) < len(prev[2]):
                self.persists_at[index] = hit  # shorter chain, not a growth
        for index, hit in (model_hits or {}).items():
            prev = self.models_at.get(index)
            if prev is None:
                self.models_at[index] = hit
                changed = True
            elif len(hit[2]) < len(prev[2]):
                self.models_at[index] = hit  # shorter chain, not a growth
        for index, hit in (declassify_hits or {}).items():
            prev = self.declassifies_at.get(index)
            if prev is None:
                self.declassifies_at[index] = hit
                changed = True
            elif len(hit[1]) < len(prev[1]):
                self.declassifies_at[index] = hit  # shorter chain, not a growth
        return changed


class _FlowChecker:
    """Walks one callable body, threading a per-binding taint environment.

    Two modes over the same transfer function (Slice B):

    * refusal mode (`infer=False`, the default): the landed behaviour — refuse
      at every sink an untrusted value reaches (G9), now *including* sinks a
      callee's inferred signature says an argument reaches transitively;
    * inference mode (`infer=True`): parameters are seeded with symbolic markers
      and the walk RECORDS which reach the return value or a sink instead of
      refusing, producing the callable's `_Signature`.
    """

    def __init__(self, model: TaintModel, filename: str, line: int,
                 signatures: dict | None = None, infer: bool = False,
                 qualname: str = "", endorse_allowed: frozenset = frozenset(),
                 endorse_label: str = "", enforce: bool = True,
                 known_callables: frozenset = frozenset(), any_sink: bool = False,
                 state_env: dict | None = None,
                 state_names: frozenset = frozenset(),
                 untrusted: bool = False,
                 provide_return: bool = False,
                 secret_config: frozenset = frozenset(),
                 config_env: dict | None = None,
                 comp_config: dict | None = None,
                 component: str = "", action: str = "",
                 scope_env: dict | None = None,
                 requires_map: dict | None = None) -> None:
        self.model = model
        self.filename = filename
        self.line = line
        # item 514: which component and which ACTION this body is, so a model
        # crossing reached from here can be judged against the `route model`
        # block that places that action. Empty for a top-level fn and for a
        # component activation body, neither of which is an action a route can
        # name - a crossing reached from one of those carries no ceiling here
        # and is judged at the routed call site that reaches it, through
        # `_Signature.models_at`.
        self.component = component
        self.action = action
        # The action's arms out of `check()`'s already-validated table, and
        # whether the component routed anything at all. Looked up ONCE per body
        # rather than per crossing, and read from the table rather than
        # re-derived from the AST (design note section 9).
        _routes = self.model.model_routes or {}
        _comp_routes = _routes.get(component) if component else None
        self.routed_component = bool(_comp_routes)
        self.route_arms = (_comp_routes or {}).get(action) if action else None
        # item 274: whether the AUTHOR is untrusted (the untrusted-author
        # profile). Under it the author cannot mint a declassifier
        # (`no_declassify`), so a G9 sink refusal has no author-side path — the
        # navigable map collapses to the single non-discriminating `blocked`
        # verdict rather than teaching a declassifier that would itself refuse.
        self.untrusted = untrusted
        # item 256 (4a.2 kind 4): this checker walks a `provide` method body, so a
        # return whose taint carries `secret` hands the bound key across the
        # service / MCP bridge and is refused at the method return. Off for module
        # `fn` bodies (a plain fn return is not itself a crossing - the secret
        # propagates through the fn's signature and is caught at whatever crossing
        # the caller reaches).
        self.provide_return = provide_return
        # The config fields of the component this body belongs to that were
        # declared `Secret[T]` (`model.secret_config`). Empty for a top-level
        # `fn`, which has no `config` to read.
        self.secret_config = secret_config
        # SPAWN-CONFIG taint (the cross-component arm). A child's `config.<f>`
        # read was seeded CLEAN unless the field was declared `Secret[T]`, so a
        # parent handing an `Untrusted[T]` value through `spawn Child with { f:
        # d }` laundered it: the child emitted `config.f` into a `Trusted[T]`
        # sink and nothing connected the two ends. The equivalent hand-off
        # through a service OPERATION was already refused, by the ordinary
        # signature machinery — a config field is the same hand-off through a
        # different door, so it is given the same treatment rather than a new
        # rule: `config_env` seeds the field with a parameter marker during
        # inference (making `<Component>#config` a callable whose "parameters"
        # are its config fields, in `comp_config` order), and the spawn site
        # applies that inferred signature exactly as a call site does.
        self.config_env: dict = config_env if config_env is not None else {}
        self.comp_config: dict = comp_config or {}
        # issues #3122/#3128: the component's `requires` bindings (`key ->
        # service`), so a `target: req` call node in this body resolves to the
        # service declaration whose `emission` flag decides whether the call is a
        # boundary crossing. Empty for a top-level `fn`, which has no requires.
        self.requires_map: dict = requires_map or {}
        # every operation name declared `emission` on any service, for the one
        # receiver spelling the lowered node cannot resolve to a service (a
        # service-typed local); see `_emission_callee`.
        self._emission_ops = frozenset(
            name for names in self.model.service_emissions.values()
            for name in names)
        # The `emit` statement node currently being walked, if any: its checks are
        # the statement arm's, so the value-form check must stand down for it and
        # not refuse the same crossing twice.
        self._emit_stmt_node = None
        self.signatures = signatures or {}
        self.infer = infer
        self.qualname = qualname
        # whether a sink refusal actually raises. Off during the state fixpoint's
        # collection sweeps (Slice B3), where a body is re-walked only to discover
        # what taint it writes into component state — the refusal pass runs after.
        self.enforce = enforce
        # Slice B4: the names that resolve to a callable the checker can NAME
        # (top-level fns, externs, service ops, constructors). A `{kind:call}`
        # through a `var` callee that is none of these and resolves to no known
        # fn value is an UNNAMEABLE indirect call — over-approximated as a sink on
        # every argument when the program has any sink at all (`any_sink`), and
        # its callee VALUE's taint always joins the result, so a captured
        # `secret`, `confidential` or `retained` value is never dropped (issue
        # #3110).
        self.known_callables = known_callables
        self.any_sink = any_sink
        # Slice B4: local bindings that hold a reference to a NAMED callable
        # (`let g = upper`), so an indirect call `g(x)` carries `upper`'s signature.
        self.fn_refs: dict[str, str] = {}
        # Slice B3: the per-component state world. `state_names` are the activation
        # bindings shared across every provide method; `state_env` is their
        # accumulated taint (join over all writers, computed to a fixpoint before
        # the refusal pass). `state_writes` records what THIS walk wrote, folded
        # back by the fixpoint driver.
        self.state_env: dict = state_env if state_env is not None else {}
        self.state_names = state_names
        self.state_writes: dict[str, Taint] = {}
        # issue #1983: the persistence RESOURCE world. `scope_env` is the
        # accumulated taint of each declared persistence resource (`(scope,
        # extern name)` -> what crossed into it), computed to a fixed point
        # before the refusal pass by `_infer_scope_env`; a read of a resource
        # mints what was written into it (`_mint_reload`). `scope_writes` records
        # what THIS walk sent across, folded back by the fixpoint driver — the
        # resource analogue of `state_env`/`state_writes`, and flow-insensitive
        # in the same way (a resource is shared state, so what enters it from any
        # crossing is reachable by any later read of it).
        self.scope_env: dict = scope_env if scope_env is not None else {}
        self.scope_writes: dict = {}
        # Slice C: the origins the enclosing declaration is allowed to `endorse`,
        # and a human label for the declassify record (the fn / `Component.method`
        # name). An `endorse[o]` with `o` not in `endorse_allowed` is refused.
        self.endorse_allowed = endorse_allowed
        self.endorse_label = endorse_label
        # provenance for the G8 audit surface (Decision 5): the origins that
        # reach an emission here, and the origins declassified here. Populated as
        # the walk proceeds; folded onto the component's IR entry by the caller.
        self.reaches: set[str] = set()
        self.declassified: set[str] = set()
        # Slice D (D2): the approval scopes threaded on emits that CARRIED taint —
        # the `with a` capability on a tainted outbound send. The policy-gated tier
        # (`web-taint may not reach net without approval`) reads these to decide
        # whether a forbidden flow is covered by an approval (the item-246 surface).
        self.reach_approvals: set[str] = set()
        # Slice C: the enriched declassify records — `{origin, method, reason,
        # line, approved}` — that ride beside the coarse `declassify:` token so
        # the audit surface shows why each downgrade was granted.
        self.declassify_records: list[dict] = []
        # inference-mode accumulators (Slice B): the taint that reaches a return
        # statement, and, per parameter index, the sink an argument reaches with
        # the naming chain behind it.
        self.return_taint: Taint = CLEAN
        self.sink_hits: dict[int, tuple] = {}
        # issue #3840: the CONTROL context, the taint of every branch condition
        # the statement being walked depends on. A value assigned, returned or
        # written into a state world under it was chosen by those conditions,
        # so it carries their taint (`_under_control`). Three parts:
        # `_pc` is the structured part, the conditions of the enclosing
        # `if`/`while`/`for`, restored when the block ends; `_exit_pc` is what a
        # `return` left behind, since every statement after a conditional
        # `return` runs only when that condition went the other way, to the end
        # of the body; `_loop_pc` is the same for `break`/`continue`, to the end
        # of the enclosing loop.
        #
        # `_exit_pc` is taken by what LEAVES the body, a returned value and a
        # state write, and not by an assignment. A binding assigned after a
        # conditional `return` cannot outlive the body except through one of
        # those two, which take the context themselves; joining it on the
        # assignment too would refuse `var a = "x"  if (c) { a = a + "y" }`
        # after an untrusted early return where `let a = if (c) ...` is
        # admitted. `_pc` and `_loop_pc` end before the body does, so an
        # assignment has to carry them out of their block.
        self._pc: Taint = CLEAN
        self._exit_pc: Taint = CLEAN
        self._loop_pc: Taint = CLEAN
        # the operand text of each `try` temporary, so the early return a `try`
        # lowers to is named by what the author wrote
        self._try_text: dict[str, str] = {}
        # inference-mode accumulator (item 472 follow-up): per parameter index,
        # the PERSISTENCE sink an argument reaches with the naming chain behind
        # it — the retention sibling of `sink_hits`, and the reason a refusal can
        # follow a retained value through a service seam whose interface says
        # nothing. See `_on_persistence`.
        self.persistence_hits: dict[int, tuple] = {}
        # inference-mode accumulator (item 514): per parameter index, the MODEL
        # crossing an argument reaches with the naming chain behind it. The
        # placement sibling of `persistence_hits`. See `_on_model_crossing`.
        self.model_hits: dict[int, tuple] = {}
        # inference-mode accumulator (issue #3113): per parameter index, the
        # verified-fn declassifier an argument reaches with the naming chain
        # behind it. See `_check_declassifier_reach`.
        self.declassify_hits: dict[int, tuple] = {}
        # the argument taints of the most-recently-walked call, so an `emit` step
        # can record the taint that flows OUTBOUND across the boundary (Decision 5)
        # — not only the emission's return, which is clean for a value-passing send.
        self._emit_args: list | None = None
        # item 256 Slice 3: the param indices of that same call the callee declares
        # `Secret[T]` — the disclosure-receiver positions. The `emit` arm consults
        # this so a `confidential` argument landing on a declared `Secret[T]`
        # receiver is ADMITTED, while one crossing to an undeclared receiver (an
        # LLM prompt, an un-approved realm, a plain service op) is refused (§7b).
        self._emit_secret_receivers: set = set()
        # while a `compensate` slot is walked: every call in it, as
        # (callee, node, argument taints), so each crossing in the slot gets
        # the emission-crossing checks, not only the outermost (issue #3180).
        self._call_log: list | None = None

    # -- the control context (issue #3840) -------------------------------------
    def _control(self) -> Taint:
        """The taint of every condition the current statement depends on."""
        return _join(_join(self._pc, self._exit_pc), self._loop_pc)

    def _under_control(self, value: Taint, leaves: bool = True) -> Taint:
        """`value` as returned or stored at this point (`leaves`), or as
        assigned to a binding: its own taint joined with the control context
        that chose it. An assignment takes the enclosing blocks' conditions
        only; see `_exit_pc`."""
        control = (self._control() if leaves
                   else _join(self._pc, self._loop_pc))
        return _join(value, control) if control.dirty else value

    def _where(self) -> str:
        return self.qualname or self.endorse_label

    def _branch_taint(self, cond: Taint, node, what: str = "") -> Taint:
        """The taint a dirty condition puts on what it decides: the condition's
        origins, each marked as arriving through this condition, with the
        condition named as one more step of the chain."""
        if not what:
            text = _cond_text(node)
            what = (f"the branch condition `{text}`" if text
                    else "a branch condition")
        where = self._where()
        if _LIFTED_ARM_RE.match(where):
            note = f"{what} in a `match` arm block"
        else:
            note = f"{what} in `{where}`" if where else what
        return Taint(cond.origins, cond.via + (note,),
                     branch={origin: note for origin in cond.origins})

    def _if_note(self, cond) -> str:
        """How the condition of an `if` step is named. A `try` lowers to an
        `if` over a generated temporary; that one is named by its operand."""
        if isinstance(cond, dict) and cond.get("kind") == "match":
            scrutinee = cond.get("scrutinee")
            name = self._var_name(scrutinee) if isinstance(scrutinee, dict) else None
            if isinstance(name, str) and name in self._try_text:
                text = self._try_text[name]
                return (f"the early return of `try {text}`" if text
                        else "the early return of a `try`")
        return ""

    # -- callee-name extraction across the two IR dialects ---------------------
    @staticmethod
    def _callee_name(node: dict) -> str | None:
        """The callable name a node invokes, across every dialect:
          * `{kind:fn, name}`                           a component host call
          * `{kind:call, callee:{kind:var, name}}`      a pure-fn call
          * `{kind:call, target:{kind:req}, method}`    a required-service method
            (`emit s.run(page)`) — the sink is keyed by the METHOD name, so a
            `Trusted[T]` service-operation parameter is enforced too.
          * `{kind:call, callee:{kind:field, name, target:{kind:instance-get}}}`
            a provision method called off a spawn handle (`s.<key>.<method>()`,
            issue #3122) — the method is the call target exactly as above.
        """
        if node.get("kind") == "fn" and isinstance(node.get("name"), str):
            return node["name"]
        if node.get("kind") == "call":
            callee = node.get("callee")
            # a pure-fn or fn-value call, across both IR dialects: `{kind:var,
            # name}` (top-level fn bodies) and `{kind:name, id}` (component bodies).
            if isinstance(callee, dict) and callee.get("kind") in ("var", "name"):
                return callee.get("name") or callee.get("id")
            # a provision method off a spawn handle: the receiver is a `field`
            # callee over an `instance-get`, not the `target: req` slot.
            if isinstance(callee, dict) and callee.get("kind") == "field":
                recv = callee.get("target")
                if (isinstance(recv, dict)
                        and recv.get("kind") == "instance-get"):
                    return callee.get("name")
            if isinstance(node.get("method"), str):
                return node["method"]
        return None

    def _emission_callee(self, node: dict) -> bool:
        """Whether a lowered call node is a declared boundary crossing.

        Issues #3122/#3128: lowering erases the `emit` marker on a call written
        in value position, so the flow walk re-derives the crossing from the
        declaration here: a host `emission` extern, or a service operation
        declared `emission` reached through this body's `requires` binding, off
        a spawn handle's provision (each naming its service on the node), or
        through a service-typed local (resolved by operation name alone)."""
        if node.get("kind") == "fn":
            return node.get("name") in self.model.emission_externs
        if node.get("kind") != "call":
            return False
        target = node.get("target")
        if isinstance(target, dict):
            if target.get("kind") == "req":
                service = self.requires_map.get(target.get("name"))
                return node.get("method") in self.model.service_emissions.get(
                    service, ())
            if target.get("kind") == "name":
                # a service-TYPED local (`fn go(t: Till) { let r = emit
                # t.ring(x) }`): the lowered node carries no type, so the
                # walk cannot name the service. Any operation of that name
                # declared `emission` is treated as one, which is the
                # fail-closed direction and the same method-name keying
                # `secret_receivers` and `sinks` already use.
                return node.get("method") in self._emission_ops
            return False
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "field":
            recv = callee.get("target")
            if isinstance(recv, dict) and recv.get("kind") == "instance-get":
                return callee.get("name") in self.model.service_emissions.get(
                    recv.get("service"), ())
        return False

    @staticmethod
    def _var_name(node: dict) -> str | None:
        if node.get("kind") == "var":
            return node.get("name")
        if node.get("kind") == "name":
            return node.get("id")
        return None

    def _line_of(self, node) -> int:
        if isinstance(node, dict):
            for key in ("line", "src_line"):
                if isinstance(node.get(key), int):
                    return node[key]
        return self.line

    # -- the sink refusal ------------------------------------------------------
    def _check_sinks(self, callee: str, arg_taints: list, node) -> None:
        """Both sink tiers at a call site: a directly-declared `Trusted[T]`
        parameter (landed), and a parameter the callee's inferred signature
        proves reaches a sink transitively (Slice B). The signature's
        `persists_at` reach is carried the same way (item 472 follow-up), so a
        persistence sink one hop further out — through a helper fn — is recorded
        on the enclosing body and refuses at the caller that named neither."""
        sink_params = self.model.sinks.get(callee)
        if sink_params:
            kind = self.model.sink_kind.get(callee, f"the trusted sink `{callee}`")
            for index in sink_params:
                if (index < len(arg_taints)
                        and _authority_dirty(arg_taints[index])):
                    # a direct sink: the naming chain ends at the sink itself.
                    self._on_sink(callee, kind, index, arg_taints[index], node,
                                  (callee,))
        sig = self.signatures.get(callee)
        if sig:
            for index, (sink_name, kind, via) in sig.reaches_sink.items():
                if (index < len(arg_taints)
                        and _authority_dirty(arg_taints[index])):
                    # a transitive sink: the callee's inferred cross-body chain.
                    self._on_sink(sink_name, kind, index, arg_taints[index],
                                  node, via)
            for index, (sink_name, scope, via) in sig.persists_at.items():
                if index < len(arg_taints):
                    self._on_persistence(sink_name, scope,
                                         [arg_taints[index]], node, via)
            # item 514: the same for a MODEL crossing one hop further in. This
            # is the arm that makes the ceiling survive a helper fn and a
            # service seam - the `route model` block is on the ACTION, and the
            # crossing very often is not in the action's own body.
            for index, (cross, cap, via) in sig.models_at.items():
                if index < len(arg_taints):
                    self._on_model_crossing(cross, cap, [arg_taints[index]],
                                            node, via)
                    self._check_model_ceiling(cross, cap, [arg_taints[index]],
                                              node, via, first_index=index)
                    self._check_model_reach(cross, cap, node)

    def _record_scope_write(self, scope: str, name: str, arg_taints: list,
                            via: tuple) -> None:
        """Record (issue #1983) that this crossing may have written tainted data
        into the persistence resource `scope`, keyed by the extern that crossed.

        This is the WRITE half of the resource fixpoint. A resource is
        flow-insensitive shared state: whatever entered it at ANY crossing is
        reachable by ANY later read of it, in this body, in another body, or
        across the call graph — so recording at the write, and joining all
        records into `scope_env` to a fixed point before the refusal pass, is
        what makes the analysis order-insensitive. Reordering the write and the
        read inside a body cannot defeat it; a read that precedes its writer
        textually is refused identically.

        Only CONCRETE origins are recorded. A symbolic parameter marker says
        nothing about a resource at rest — it is a value the caller has not been
        seen to supply yet — and recording one would make the table a function of
        inference-mode bookkeeping rather than of the program."""
        for at in arg_taints:
            origins = frozenset(o for o in at.origins if _param_index(o) is None)
            if not origins:
                continue
            key = (scope, name)
            self.scope_writes[key] = _join(
                self.scope_writes.get(key, CLEAN), Taint(origins, at.via + via))

    def _mint_reload(self, callee: str, result: Taint) -> Taint:
        """A value crossing OUT of a persistence resource (issue #1983).

        `emission[fs] fn read(p: Str) -> Str` declares no origin, so the host
        round trip `fetch -> write -> read -> announce` used to launder: the
        reader's declared return type says nothing about what was in the
        resource, and the resource's contents are not the reader's to declare.
        The result of a read therefore carries what OTHER crossings wrote into
        the same resource, with the read named as one more step of the chain.

        The same extern's own writes are excluded: a `write`'s result is not
        read-back data, so `emit write(p, v)` does not re-mint its own argument
        (a `read -> write` round trip stays admitted). An empty table — a program
        that never crossed a persistence scope with a tainted value — leaves
        every result byte-identical."""
        scope = self.model.persistence_sinks.get(callee)
        if scope is None or not self.scope_env:
            return result
        carried: Taint | None = None
        for (sscope, name), taint in self.scope_env.items():
            if sscope != scope or name == callee or not taint.origins:
                continue
            carried = taint if carried is None else _join(carried, taint)
        if carried is None:
            return result
        return _join(result, Taint(carried.origins, carried.via + (callee,)))

    def _on_sink(self, sink_name: str, kind: str, index: int, arg_taint: Taint,
                 node, internal_via: tuple) -> None:
        """A tainted argument has reached a sink. In inference mode record which
        parameter markers reached it (extending the naming chain with this
        callable's own qualified name); in refusal mode raise G9."""
        if self.infer:
            for origin in arg_taint.origins:
                pidx = _param_index(origin)
                if pidx is None:
                    continue
                via = (self.qualname,) + internal_via if self.qualname else internal_via
                note = arg_taint.branch.get(origin)
                if note is not None:
                    # issue #3840: the parameter reaches this sink only by
                    # deciding a branch; keep the condition in the chain.
                    via = via[:1] + (note,) + via[1:] if self.qualname \
                        else (note,) + via
                prev = self.sink_hits.get(pidx)
                if prev is None or len(via) < len(prev[2]):
                    self.sink_hits[pidx] = (sink_name, kind, via)
            return
        if not self.enforce:
            return
        concrete_origins = sorted(o for o in arg_taint.origins
                                  if _param_index(o) is None)
        origins = ", ".join(concrete_origins)
        chain_parts = arg_taint.via + internal_via
        chain = " -> ".join(chain_parts) if chain_parts else "an untrusted value"
        # issue #3840: a value that carries the origin only because a branch
        # condition read it has no untrusted DATA in it. The refusal names the
        # condition; without it the author is told a literal is untrusted.
        authority = [o for o in concrete_origins
                     if _retention.policy_of_origin(o) is None]
        chosen = ""
        if authority and all(o in arg_taint.branch for o in authority):
            chosen = (": the value was chosen by "
                      f"{arg_taint.branch[authority[0]]}")
        raise RevlError(
            self.filename, self._line_of(node),
            f"untrusted value ({origins}) flows into {kind} at argument "
            f"{index + 1} of `{sink_name}` — untrusted input cannot directly "
            f"create authority (G9)" + chosen,
            hint=("no untrusted data is in the value, but an untrusted "
                  "condition chose it, so it is as untrusted as the condition. "
                  "To admit it, " if chosen else "")
                 + "declassify it on the way in: parse it with a `verified fn` that "
                 "returns `Trusted[T]` (the failure branch is a typed `Result`, "
                 "not a smuggled string), or endorse it at a declared point — "
                 "`endorse[<origin>](<value>, reason = \"...\")`, an audited, "
                 "policy-forbiddable downgrade the enclosing declaration must "
                 f"grant. The tainting path is {chain}.",
            code="G9", category="taint-flow",
            navigate=self._sink_navigate(sink_name, kind, concrete_origins),
            plain=_plain("G9", "branch" if chosen else "flow", sink_name),
        )

    def _on_persistence(self, sink_name: str, scope: str, arg_taints: list,
                        node, internal_via: tuple) -> None:
        """A parameter of this body reaches a PERSISTENCE sink (item 472
        follow-up). Inference mode only: the refusal needs the concrete retention
        origin and the deadline, and neither exists while a body is being walked
        for its shape — the symbolic parameter marker is what is in hand here.

        The retention sibling of `_on_sink`, and the reason G-RETAIN survives a
        service seam. A caller that hands a `Retained[T, P]` value to a service
        operation names no sink: the interface parameter is unqualified (the only
        shape a caller across a unit boundary ever sees) and the PROVIDER's body
        is what writes. Recording the reach on the operation's signature is what
        lets the refusal happen at the caller's crossing instead of nowhere."""
        # issue #1983: the resource record is taken in EVERY mode — it is the
        # write half of the resource fixpoint, not a refusal — and here it
        # catches the write the caller makes through a helper fn / service op
        # (`save(p, page)` where `save` owns the `write`), which the direct
        # record in `_taint_of_call` cannot see.
        self._record_scope_write(scope, sink_name, arg_taints,
                                 tuple(internal_via))
        if not self.infer:
            return
        for at in arg_taints:
            for origin in at.origins:
                pidx = _param_index(origin)
                if pidx is None:
                    continue
                via = (self.qualname,) + internal_via if self.qualname else internal_via
                prev = self.persistence_hits.get(pidx)
                if prev is None or len(via) < len(prev[2]):
                    self.persistence_hits[pidx] = (sink_name, scope, via)

    def _on_declassifier(self, declassifier: str, arg_taints: list,
                         internal_via: tuple) -> None:
        """A parameter of this body reaches a verified-fn declassifier (issue
        #3113). Inference mode only, the exact shape of `_on_persistence`: the
        refusal needs the CONCRETE `secret` / `confidential` origin, and only the
        symbolic parameter marker is in hand while a body is walked for its shape.
        Recording the reach on this callable's signature is what lets the refusal
        happen at the caller that hands the value to a wrapper of the
        declassifier, rather than nowhere."""
        for at in arg_taints:
            for origin in at.origins:
                pidx = _param_index(origin)
                if pidx is None:
                    continue
                via = ((self.qualname,) + internal_via if self.qualname
                       else internal_via)
                prev = self.declassify_hits.get(pidx)
                if prev is None or len(via) < len(prev[1]):
                    self.declassify_hits[pidx] = (declassifier, via)

    def _check_declassifier_reach(self, callee: str, arg_taints: list,
                                  node) -> None:
        """A call whose callee's inferred signature says an argument reaches a
        verified-fn declassifier (issue #3113). In inference mode the reach is
        carried onto this body's own signature, so a wrapper of a wrapper is
        covered; in refusal mode a `secret` or `confidential` argument at that
        position is refused here, exactly as it is at a direct call of the
        declassifier (4a.3)."""
        sig = self.signatures.get(callee)
        if not sig or not sig.declassifies_at:
            return
        for index, (declassifier, via) in sorted(sig.declassifies_at.items()):
            if index >= len(arg_taints):
                continue
            at = arg_taints[index]
            if self.infer:
                self._on_declassifier(declassifier, [at], via)
                continue
            if not self.enforce:
                continue
            chain = " -> ".join(via + (declassifier,))
            kind = f"a verified-fn declassifier (`{declassifier}`, via {chain})"
            if _carries_secret(at):
                self._refuse_secret(callee, kind, index, at, node)
            if _carries_confidential(at):
                self._refuse_confidential(callee, kind, index, at, node)

    def _on_model_crossing(self, crossing: str, capability: str,
                           arg_taints: list, node, internal_via: tuple) -> None:
        """A parameter of this body reaches a MODEL crossing (item 514).

        Inference mode only, and the exact shape of `_on_persistence`. The
        refusal needs the CONCRETE origin and the route table of the ACTION the
        value crossed from, and neither is in hand while a body is walked for
        its shape - a symbolic parameter marker is. Recording the reach on this
        callable's signature is what lets the ceiling refuse at the routed
        provide method that hands the value in, rather than nowhere: a helper
        `fn` and a provider body carry no `route model` block of their own, and
        a component's route is keyed to its ACTION.
        """
        if not self.infer:
            return
        for at in arg_taints:
            for origin in at.origins:
                pidx = _param_index(origin)
                if pidx is None:
                    continue
                via = (self.qualname,) + internal_via if self.qualname else internal_via
                prev = self.model_hits.get(pidx)
                if prev is None or len(via) < len(prev[2]):
                    self.model_hits[pidx] = (crossing, capability, via)

    def _check_model_ceiling(self, crossing: str, capability: str,
                             arg_taints: list, node,
                             internal_via: tuple = (),
                             first_index: int = 0) -> None:
        """The origin ceiling on the model role (roadmap item 514, issue #1188).

        A value whose taint carries a confidentiality origin has reached a
        `model.*` crossing. Item 249 knows what the value IS and item 512 knows
        where this action's model calls may GO; this is the join of the two, and
        it is the half that makes `* -> cloud` a confinement statement about a
        VALUE rather than a definition about a written arm.

        WHICH WAY IT FAILS. `model_route.admits` returns an admitting verdict
        on exactly one path - an arm names the origin and its role is declared
        `on_device`. An action a routed component did not route, an origin no
        arm names, and a placement that is `off_device` all refuse. There is no
        path on which an undetermined placement admits, which is the failure
        direction this whole item exists to correct: the shape the repository
        keeps finding on the wrong side is state keyed to a thing that outlived
        the thing meant to bound it, failing open, and a ceiling that admits
        when it cannot place the value is precisely that.

        The `secret` origin is NOT judged here (`model_route.CEILING_ORIGINS`
        holds `confidential` alone). Item 256 refuses a bound provider key at
        every crossing kind but one, and that one - the section-4b re-entry
        into the same bound capability's own extern body - is the provider
        making its own call, which this rule has no business refusing. The
        declaration half is unaffected: `check()` still refuses an ARM naming
        `secret` and still cites `G-SECRET-FLOW` for it.
        """
        from . import model_route as _mr  # noqa: PLC0415 - import cycle

        if self.infer or not self.enforce:
            return
        if not self.action:
            # a top-level fn or an activation body: no action, so no route to
            # be judged against here. The reach is recorded on the signature
            # (`_on_model_crossing`) and refused at the routed caller instead.
            return
        for offset, at in enumerate(arg_taints):
            index = first_index + offset
            for origin in sorted(at.origins):
                if origin not in _mr.CEILING_ORIGINS:
                    continue
                verdict = _mr.admits(self.route_arms, origin,
                                     self.routed_component)
                if verdict.ok:
                    continue
                chain_parts = at.via + internal_via + (crossing,)
                chain = (" -> ".join(chain_parts) if chain_parts
                         else f"a {origin} value")
                message, hint = _mr.ceiling_refusal(
                    verdict, origin, self.action,
                    self.component or "this component", crossing, capability,
                    index, chain)
                raise RevlError(
                    self.filename, self._line_of(node), message,
                    hint=hint, code=_mr.CODE, category=_mr.CATEGORY,
                    plain=_plain("G-MODEL-PLACE", "ceiling", crossing),
                )

    def _check_model_reach(self, crossing: str, capability: str, node) -> None:
        """The crossing side of the model placement (item 512, slice 4).

        `check()` decided which roles the action MAY reach; this decides which
        it DOES. A crossing whose declared capability is `model.<R>`, with `R`
        a declared `model role`, is placed on `R`, and an action that wrote a
        `route model` block reaches exactly the roles that block names. A
        crossing on any other role is refused.

        WHICH WAY IT FAILS. Toward refusing, and it never widens: the block is
        the complete list, so the answer to "this crossing goes somewhere the
        block does not name" is a refusal and not an added arm. That is the
        property item 515's own inheritance note asks for - a scheduler must
        not be able to pick a role no arm names - and a permission that a later
        item can widen from the outside is not a permission.

        WHAT IT DELIBERATELY DOES NOT DO. An action with NO block is untouched,
        the same line `admits()` draws for an unrouted component: a program
        that declared no placement is judged by the rules that judged it before
        item 512, and making `route model` mandatory is a different item. A
        program that declares no `model role` is untouched twice over, because
        `role_of_crossing` then reads every `model.*` token as the operation
        name it has always been.

        It runs AFTER the origin ceiling at both call sites, on purpose. A
        crossing can be both misplaced and carrying a confidential value, and
        the value side is the half a confidential input can actually be lost
        through, so its diagnostic is the one the author should see first.
        """
        from . import model_route as _mr  # noqa: PLC0415 - import cycle

        if self.infer or not self.enforce:
            return
        if not self.action or self.route_arms is None:
            return
        role = _mr.role_of_crossing(capability, self.model.model_roles)
        if role is None or role in _mr.reach_of(self.route_arms):
            return
        message, hint = _mr.reach_refusal(
            role, self.action, self.component or "this component", crossing,
            capability, self.route_arms)
        raise RevlError(
            self.filename, self._line_of(node), message,
            hint=hint, code=_mr.CODE, category=_mr.CATEGORY,
            plain=_plain("G-MODEL-PLACE", "reach", crossing),
        )

    def _refuse_secret(self, sink_name: str, kind: str, index: int | None,
                       arg_taint: Taint, node) -> None:
        """A capability-bound secret (item 256) has reached a boundary crossing.
        Refuse it unconditionally - the bound key is refused at EVERY crossing kind
        (4a.2), with no declassifier (4a.3). The one crossing that does NOT refuse
        is a re-entry into an extern body of the same bound capability, which is
        handled upstream by the `model.sources` early return (a call to a bound
        emission returns before any raise - 4b), never here."""
        chain_parts = arg_taint.via + (sink_name,)
        chain = " -> ".join(chain_parts) if chain_parts else "the bound key"
        where = (f" at argument {index + 1} of `{sink_name}`"
                 if index is not None else f" of `{sink_name}`")
        raise RevlError(
            self.filename, self._line_of(node),
            f"a capability-bound secret flows into {kind}{where} - a bound "
            f"provider key can never leave its capability's own extern bodies, "
            f"and no revl construct or declared crossing may carry it out "
            f"(G-SECRET)",
            hint="a `secret NAME for CAP` value is confined to CAP's emission "
                 "bodies by construction: it has NO declassifier (`endorse[secret]` "
                 "is refused) and no allowed sink except a re-emission through the "
                 "same bound capability. If a host body reflected the injected key "
                 "into a return, stop reflecting it - the key is a host-scope local "
                 "handed straight to the provider call, never a revl value. The "
                 f"reflecting path is {chain} "
                 "(docs/design/256-capability-bound-secrets.md §4).",
            code="G-SECRET", category="taint-secret",
            plain=_plain("G-SECRET", "flow", sink_name),
        )

    def _refuse_confidential(self, sink_name: str, kind: str, index: int | None,
                             arg_taint: Taint, node) -> None:
        """A `Secret[T]` value (origin `confidential`, item 256 Slice 3) has
        reached a DISCLOSURE sink (§7b): a log, an ordinary JSON serialization, an
        LLM prompt, an MCP tool return, an un-approved realm crossing, or a
        capability crossing whose receiver does not declare `Secret[T]`. Refused
        with G-SECRET-FLOW. Unlike `secret`, a `confidential` value is NOT refused
        everywhere: it is admitted at a declared `Secret[T]` receiver (the caller
        checks that before reaching here) and declassifiable at a declared
        `endorse[confidential]` (§7c)."""
        chain_parts = arg_taint.via + (sink_name,)
        chain = " -> ".join(chain_parts) if chain_parts else "a Secret[T] value"
        where = (f" at argument {index + 1} of `{sink_name}`"
                 if index is not None else f" of `{sink_name}`")
        # issue #3840: the value may hold none of the secret and still be a
        # choice a condition on the secret made; name that condition.
        note = arg_taint.branch.get(CONFIDENTIAL_ORIGIN)
        chosen = f": the value was chosen by {note}" if note else ""
        raise RevlError(
            self.filename, self._line_of(node),
            f"a Secret[T] value flows into {kind}{where} - a confidential value "
            f"may not reach a disclosure sink (a log, an ordinary serialization, "
            f"an LLM prompt, an MCP tool return, or a capability crossing whose "
            f"receiver does not declare `Secret[T]`) (G-SECRET-FLOW)" + chosen,
            hint=("the value is a choice a condition on the secret made, so it "
                  "discloses what that condition learned: endorse the "
                  "condition, or the chosen value, at a declared "
                  "`endorse[confidential]` slot. " if chosen else "")
                 + "a `Secret[T]` value crosses a boundary ONLY where the receiving "
                 "side declares a `Secret[T]` parameter (the dual of a `Trusted[T]` "
                 "sink), and downgrades ONLY at a declared, audited "
                 "`endorse[confidential](<value>, reason = \"...\")` slot. Route it "
                 "through a declared `Secret[T]` receiver, or endorse it at a "
                 f"declared point. The disclosing path is {chain} "
                 "(docs/design/256-capability-bound-secrets.md §7).",
            code="G-SECRET-FLOW", category="taint-secret-flow",
            plain=_plain("G-SECRET-FLOW", "flow", sink_name),
        )

    def _refuse_retention(self, sink_name: str, scope: str, index: int,
                          policy, arg_taint: Taint, node,
                          internal_via: tuple | None = None) -> None:
        """A `Retained[T, P]` value has reached a PERSISTENCE SINK past P's
        deadline (G-RETAIN, item 472).

        The flow-level sibling of `_refuse_retention_declaration`: that one
        refuses a crossing that DECLARES it persists a retained value, this one
        refuses a retained value that ARRIVES at a durable-storage crossing from
        anywhere the flow walk can follow it, so a value minted by a
        `Retained[T, P]`-returning extern is refused at a sink whose own
        parameter carries no qualifier.

        `internal_via` is the cross-body naming chain when the sink is reached
        THROUGH a call the caller never named — a service seam, where the
        provider's body holds the sink. Absent, the chain ends at the sink
        itself, exactly as before.

        A declared legal hold has already been applied by `policy.expired`, so a
        held policy never reaches here: keeping the data is the hold's whole
        instruction, and overriding the deadline is what it is for."""
        chain_parts = arg_taint.via + (tuple(internal_via) if internal_via
                                       else (sink_name,))
        chain = " -> ".join(chain_parts) if chain_parts else "a Retained value"
        as_of = self.model.retention_as_of
        # issue #2695: a DECLARED derivation says more than "retained": it names
        # the class and the declaration that made the value. Read off the origin
        # the derivation minted, so the sentence survives any number of hops the
        # value took on the way to the sink.
        made = ""
        for _origin in sorted(arg_taint.origins):
            _d = _retention.derivation_of_origin(_origin)
            if _d is not None and _retention.policy_of_origin(
                    _origin) == policy.name:
                _kind, _callee, _source = _d
                made = (f" The value is a declared `{_kind}` derivative of "
                        f"`{_source}`, made by `{_callee}` (`derives {_kind} "
                        f"of {_source}`).")
                break
        raise RevlError(
            self.filename, self._line_of(node),
            f"a `Retained[T, {policy.name}]` value flows into the persistence "
            f"sink `{sink_name}` (a `{scope}` crossing) at argument "
            f"{index + 1}, and that policy's retention deadline passed at "
            f"{as_of.isoformat().replace('+00:00', 'Z')} — data past its "
            f"retention deadline may not be written to durable storage "
            f"(G-RETAIN)." + made + f" The retaining path is {chain}",
            hint=_retention_hint(policy, scope),
            code="G-RETAIN", category="retention",
            plain=_plain("G-RETAIN", "past_deadline", sink_name))

    def _sink_navigate(self, sink_name: str, kind: str, origins: list) -> dict:
        """The taint-sink family's nearest allowed (item 274, design §2.1),
        computed from the model in hand: the in-scope declassifiers, the endorse
        form with the concrete origin, and blocked-when-forbidden.

        Under the untrusted-author profile (`no_declassify`), the author cannot
        mint or reach its own declassifier, so there is no author-side path: the
        record collapses to the single non-discriminating `blocked` verdict, and
        the honest hint is to return the untrusted value to the harness. On the
        trusted view the alternatives are enumerated."""
        from . import navigate as nav  # noqa: PLC0415 — lazy, additive
        origin = origins[0] if origins else "<origin>"
        if self.untrusted:
            # `no_declassify`: no author-side path exists, and the record must be
            # byte-identical to every other policy-family refusal under this
            # profile so the author cannot tell which gate fired (design §4).
            return nav.collapsed()
        alts = []
        # the in-scope declassifiers, by name. A `verified fn` returning
        # `Trusted[T]` is exactly what the sink accepts, so routing the value
        # through one clears THIS gate by construction — the declassifier being
        # in scope is a static fact at the refusal site (immutable operand).
        for dname in sorted(self.model.declassifiers):
            alts.append(nav.alternative(
                enacts=nav.ENACTS_AUTHOR,
                action=(f"parse it through the in-scope declassifier "
                        f"`{dname}` (a `verified fn` returning `Trusted[T]`) "
                        f"before the sink"),
                ref=dname, clears=True))
        # the endorse form with the concrete origin. Whether the enclosing
        # declaration already grants `endorse[origin]` decides the marker: a
        # granted slot clears the gate; an ungranted one needs the author to add
        # the slot first, so it is a `candidate`.
        granted = origin in self.endorse_allowed
        alts.append(nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=(f"endorse it at a declared point: "
                    f"`endorse[{origin}](<value>, reason = \"...\")`"
                    + ("" if granted
                       else f" (declare the slot first: `endorse[{origin}] "
                            f"fn ...` on the enclosing declaration)")),
            ref=f"endorse[{origin}]", clears=granted))
        return nav.record(
            family="taint-sink",
            refused={"sink": sink_name, "kind": kind, "origins": origins},
            blocked=False, alternatives=alts, profile=None)

    # -- the scoped declassifier (Slice C) -------------------------------------
    def _endorse(self, node, arg_taints: list) -> Taint:
        """A scoped `endorse[<origin>](v, reason=...)`: authorise the downgrade
        against the enclosing declaration's declared slot, record it on the audit
        surface, and return CLEAN.

        In INFERENCE mode the fixed point neither enforces nor records the audit
        surface, but it MUST stay origin-precise and value-precise across the
        call boundary (item 249, Finding 1). A scoped `endorse[<origin>]` is NOT
        a blanket sanitizer, and it does not change its operand: it returns a
        new value with its own declared origin cleared. So each parameter marker
        on the operand becomes an ENDORSED marker on the result, naming the
        parameter and the origin cleared, and the parameter itself keeps its
        plain marker. The call site subtracts the origin only on the path the
        endorsed marker took to the return: a `web` endorse over a
        `fs`/`secret`/... argument launders nothing, and a body that endorses a
        parameter and then returns the parameter, or anything else computed from
        it, launders nothing either. A bare (originless) endorse is the only
        full clean-out, matching the enforcing pass's blanket-clean fallback."""
        meta = node.get("endorse") if isinstance(node, dict) else None
        origin = meta.get("origin") if isinstance(meta, dict) else None
        if self.infer:
            value_taint = arg_taints[0] if arg_taints else CLEAN
            if origin is None:
                return CLEAN
            renamed: dict = {}
            for o in value_taint.origins:
                parts = _endorsed_parts(o)
                if parts is not None:
                    # an endorse of an endorse result: both origins are cleared
                    renamed[o] = _endorsed_marker(parts[0], parts[1] | {origin})
                elif _seed_parts(o) is not None:
                    # the origin a parameter's declared qualifier seeds stands
                    # for the argument. It leaves with the plain marker: the
                    # call site rebuilds the parameter's contribution from the
                    # real argument.
                    continue
                elif _param_index(o) is not None:
                    renamed[o] = _endorsed_marker(_param_index(o), {origin})
                elif o != origin:
                    # a body-minted origin (a source called inside the body):
                    # the endorse clears only its own declared origin, with or
                    # without a parameter joined into the same value, and even
                    # when a parameter's declaration seeds the same origin. A
                    # matching endorse (X over an X value) still clears to empty.
                    renamed[o] = o
            if not renamed:
                return CLEAN
            branch: dict = {}
            for o, new in renamed.items():
                note = value_taint.branch.get(o)
                if note is not None:
                    branch.setdefault(new, note)
            # an origin two operand origins both map to is branch-only only
            # when every one of them was
            for o, new in renamed.items():
                if o not in value_taint.branch:
                    branch.pop(new, None)
            return Taint(frozenset(renamed.values()), value_taint.via,
                         branch=branch)
        # the state-collection sweeps (Slice B3, enforce=False) re-walk method
        # bodies only to discover state writes and carry no declared-endorse slot;
        # the undeclared-endorse refusal belongs to the enforcing pass alone.
        if not self.enforce:
            value_taint = arg_taints[0] if arg_taints else CLEAN
            if origin is None:
                return CLEAN
            residual = frozenset(o for o in value_taint.origins if o != origin)
            return Taint(residual, value_taint.via) if residual else CLEAN
        # item 256 (4a.3): `endorse[secret]` is refused UNCONDITIONALLY, before
        # the declared-slot check, so no declaration can ever grant it. A bound
        # provider key has no "I know what I am doing" downgrade edge - this is the
        # sharp line from the section-7 `confidential` origin, which DOES have a
        # declared, audited downgrade. The two carry disjoint origins precisely so
        # no declassifier can confuse them (CRITICAL 1 fix).
        if origin == SECRET_ORIGIN:
            raise RevlError(
                self.filename,
                self._line_of(meta if isinstance(meta, dict) else node),
                "`endorse[secret]` is refused: a capability-bound secret has no "
                "declassifier - a bound provider key can never be downgraded "
                "(G-SECRET)",
                hint="there is no audited downgrade for a bound key, by design. "
                     "Remove the `endorse[secret]`; the key belongs only in its "
                     "capability's own extern bodies as a host-scope local, never "
                     "as a revl value (docs/design/256-capability-bound-secrets.md "
                     "§4a.3).",
                code="G-SECRET", category="taint-secret",
                plain=_plain("G-SECRET", "endorse", "endorse[secret]"),
            )
        # the declared-slot authorisation: the enclosing fn / operation must
        # declare `endorse[<origin>]`, or the downgrade is refused at admission —
        # a declassification is never ambient (Slice C, the whole claim).
        if origin is not None and origin not in self.endorse_allowed:
            where = self.endorse_label or "this declaration"
            declared = ", ".join(f"`endorse[{o}]`"
                                 for o in sorted(self.endorse_allowed)) or "none"
            raise RevlError(
                self.filename, self._line_of(meta if isinstance(meta, dict) else node),
                f"undeclared declassification: `endorse[{origin}]` is used in "
                f"`{where}`, but its declaration does not grant it — a downgrade "
                f"must appear in the enclosing declaration (G9)",
                hint=f"declare the slot on the enclosing `fn`/operation — "
                     f"`endorse[{origin}] fn ...` (or `emission endorse[{origin}] "
                     f"fn ...` on the service operation). It declares {declared} "
                     f"today. A declared endorse is auditable and "
                     f"policy-forbiddable (item 249, Slice C).",
                code="G9", category="taint-declassify",
                plain=_plain("G9", "undeclared_endorse", f"endorse[{origin}]"),
            )
        # record the downgraded origin on the audit surface (Decision 5).
        value_taint = arg_taints[0] if arg_taints else CLEAN
        if origin is not None:
            self.declassified.add(origin)
        else:
            self.declassified |= {o for o in value_taint.origins
                                  if _param_index(o) is None}
        if isinstance(meta, dict):
            approval = meta.get("approval") or {}
            self.declassify_records.append({
                "origin": origin,
                "method": self.endorse_label,
                "reason": meta.get("reason"),
                "line": meta.get("line"),
                **({"approved": approval.get("capability")}
                   if approval.get("capability") else {}),
            })
        # origin-precise downgrade: `endorse[<origin>]` clears ONLY the declared
        # origin, so a value carrying a second, un-endorsed origin is still
        # refused at a sink (a downgrade is scoped, never a blanket clean). A
        # bare (originless) endorse falls back to a full clean.
        if origin is None:
            return CLEAN
        residual = frozenset(o for o in value_taint.origins if o != origin)
        return Taint(residual, value_taint.via) if residual else CLEAN

    # -- expression taint ------------------------------------------------------
    def _taint_of_name(self, var: str, env: dict) -> Taint:
        """What a bare name reads: the body's own binding, else a component
        STATE world of that name (Slice B3). The world itself is the value, so
        it carries what every writer put in it, exactly as a `store.get(k)`
        read does. Without the second lookup a method that returns the world,
        or hands it to a helper, read it clean."""
        bound = env.get(var)
        if bound is not None:
            return bound
        if var in self.state_names:
            return self.state_env.get(var, CLEAN)
        return CLEAN

    def taint_of(self, node, env: dict) -> Taint:
        if isinstance(node, list):
            result = CLEAN
            for item in node:
                result = _join(result, self.taint_of(item, env))
            return result
        if not isinstance(node, dict):
            return CLEAN

        kind = node.get("kind")

        # a variable reference: whatever the binding carries
        var = self._var_name(node)
        if var is not None and kind in ("var", "name"):
            return self._taint_of_name(var, env)

        # a component config read. Ordinarily trusted by construction, exactly
        # like a literal — the author wrote the field and the operator supplies
        # its value. A field DECLARED `Secret[T]`, though, is a declared
        # confidential INPUT: the operator hands the component a credential, and
        # every §7 rule downstream (a disclosure sink, an emission crossing, the
        # provide-method return across the service / MCP bridge and the placement
        # seam) has to see it as one. It is the third mint of the `confidential`
        # origin, beside a `Secret[T]` extern return and a `Secret[T]` parameter,
        # and the only one that had no seed here.
        if kind == "config":
            fname = node.get("field")
            if fname in self.secret_config:
                return Taint(frozenset({CONFIDENTIAL_ORIGIN}),
                             (f"config.{fname}",))
            return self.config_env.get(fname, CLEAN)

        # a literal is trusted by construction (Decision 2, trusted origins)
        if kind in ("lit", "int", "float", "string", "str", "bool"):
            return CLEAN

        # a read of / write into a component STATE world (Slice B3): a call whose
        # receiver is a state binding (`store.get(k)`, `store.insert(k, v)`) reads
        # the world's accumulated taint and records any tainted argument as a write.
        if kind == "call" and self.state_names:
            target = node.get("target")
            if isinstance(target, dict):
                tname = target.get("id") or target.get("name")
                if tname in self.state_names:
                    return self._taint_of_state_access(tname, node, env)

        # a call / emission: check its sinks, then compute the result's taint
        callee = self._callee_name(node)
        if callee is not None:
            callee_node = node.get("callee")
            indirect = (node.get("kind") == "call"
                        and isinstance(callee_node, dict)
                        and callee_node.get("kind") in ("var", "name"))
            value = self._taint_of_call(callee, node.get("args") or [], env, node,
                                        indirect=indirect)
            self._check_value_crossing(node, callee)
            return self._mint_reload(callee, value)

        # record construction is field-granular (Slice B): each field carries its
        # own taint, so a later read of a clean field stays clean even when a
        # sibling field is untrusted. The record value's `origins` is still the
        # union, so passing the whole record to a sink refuses.
        if kind == "record":
            fields: dict = {}
            origins: frozenset = frozenset()
            via: tuple = ()
            for pair in node.get("fields") or []:
                if not (isinstance(pair, (list, tuple)) and len(pair) == 2):
                    continue
                fname, fval = pair[0], pair[1]
                ft = self.taint_of(fval, env)
                fields[fname] = ft
                if ft.dirty:
                    origins = origins | ft.origins
                    if not via:
                        via = ft.via
            return Taint(origins, via, fields)

        # a field read takes the field's own taint when the record shape is
        # known; otherwise it falls back to the record join (no-false-clean).
        if kind == "field":
            target = self.taint_of(node.get("target"), env)
            fname = node.get("name")
            if fname in target.fields:
                return target.fields[fname]
            return Taint(target.origins, target.via, branch=target.branch)

        # `endorse(...)` lowers to a marker node (Decision 3.2): its result is
        # declassified — trusted — and the audited downgrade is recorded.
        if kind == "endorse":
            self.taint_of(node.get("expr"), env)  # still walk for inner sinks
            return CLEAN

        # `spawn C with { <field>: <value> }`: the config hand-off is a CALL
        # into the child, whose "parameters" are its config fields. Apply the
        # child's inferred config signature the way any call site applies a
        # callee's, so a tainted value landing on a field the child sinks is
        # refused HERE, at the hand-off the author wrote.
        if kind == "spawn":
            child = node.get("component")
            fields = self.comp_config.get(child)
            if fields:
                supplied = node.get("config") or {}
                arg_taints = [self.taint_of(supplied.get(f), env)
                              if f in supplied else CLEAN
                              for f in fields]
                self._check_sinks(f"{child}#config", arg_taints, node)
                self._check_config_hand_off(child, fields, arg_taints, node)
            return self._union_children(node, env)

        # an `if` EXPRESSION: the value is one of the arms, chosen by the
        # condition, so it carries the condition's taint as well as the arms'.
        # The union fallback always did that; this arm only marks the
        # condition's origins as arriving through the branch, so the refusal
        # names the condition exactly as it does for the statement form and
        # for a helper fn (issue #3840).
        if kind == "if" and "cond" in node:
            cond_taint = self.taint_of(node.get("cond"), env)
            chose = (self._branch_taint(cond_taint, node.get("cond"))
                     if cond_taint.dirty else CLEAN)
            # the arms run under the condition, as the arms of the statement
            # form do: a state write inside one is a write the condition chose
            saved_pc = self._pc
            self._pc = _join(saved_pc, chose)
            arms = CLEAN
            for key, value in node.items():
                if key not in ("kind", "cond", "line", "src_line"):
                    arms = _join(arms, self.taint_of(value, env))
            self._pc = saved_pc
            return _join(arms, chose)

        # a `match`: each arm's binder is the scrutinee's payload, so it carries
        # the scrutinee's taint into the arm body (issue #3190). Without this the
        # binder read as an unbound name, CLEAN, and a sink called inside the
        # arm saw the unwrapped value as trusted.
        if kind == "match":
            return self._taint_of_match(node, env)

        # binary op / interpolation: the union join — a trusted prefix does not
        # launder an untrusted suffix (Decision 2, concatenation).
        if kind in ("bin", "interp", "template", "concat"):
            return self._union_children(node, env)

        # `arrow`: a parameter SHADOWS an outer binding of the same name for the
        # body, so the capture join must read the body against an env that seeds
        # a shadowing parameter clean. Without this, `(t: Str) => t` over a
        # tainted outer `t` is read as CAPTURING it, and the closure is tainted
        # by a value its body never reads. The over-approximation predates the
        # callee-value join, but it only produced a refusal when `any_sink` was
        # true; now that the join runs for every unnameable indirect call,
        # seeding the parameters is what keeps a shadowing closure clean.
        #
        # The body is ALSO walked against the enclosing environment, as it
        # always was. That walk is what keeps a sink INSIDE the arrow body
        # judged where it is written: `(row: Str) => db_put(row)` called with a
        # retained `row` still sees the retained origin and refuses, so seeding
        # the parameter for the VALUE cannot hide a write behind a shadowing
        # parameter. The two walks are the pre-existing body walk (for sinks and
        # for inference) and the exact capture join (for the closure's value).
        if kind == "arrow":
            # a parameter hides a state world of the same name as it hides an
            # outer binding, so both are read through `_taint_of_name`
            shadowed = [p for p in _param_names(node.get("params") or [])
                        if self._taint_of_name(p, env).dirty]
            if not shadowed:
                return self._union_children(node, env)
            inner = dict(env)
            for pname in shadowed:
                inner[pname] = CLEAN
            self._union_children(node, env)
            return self._union_children(node, inner)

        # everything else (record/list/field/index/if/...) is walked
        # with a union fallback: taint only ever *disappears* at a literal or a
        # declassifier, never by falling through an unmodelled node. This is the
        # no-false-clean invariant (Decision 2 propagation, residual risk 3).
        return self._union_children(node, env)

    def _taint_of_match(self, node: dict, env: dict) -> Taint:
        """A `match` expression. Each arm body is walked with its binder bound
        to the scrutinee's taint, the counterpart of the `for` loop binder in
        `_loop`. The binder takes the scrutinee's `fields` when it has them (a
        record payload of `Some`/`Ok`/`Err` keeps its per-field taint), so a
        clean field of a partly-untrusted record stays clean inside the arm.
        Which arm runs is not known statically, so every binder gets the whole
        scrutinee taint, the `Err` arm of an `Ok`-built value included.

        The match VALUE still joins the scrutinee, as the union fallback did:
        the arm the scrutinee selects is itself a flow from it."""
        scrutinee = self.taint_of(node.get("scrutinee"), env)
        result = scrutinee
        # issue #3840: which arm runs is the scrutinee's choice, so an arm body
        # is under it as an `if` arm is under its condition. The match VALUE
        # already joins the scrutinee; this is for a state write inside an arm.
        saved_pc = self._pc
        if scrutinee.dirty:
            text = _cond_text(node.get("scrutinee"))
            self._pc = _join(saved_pc, self._branch_taint(
                scrutinee, None,
                f"the `match` on `{text}`" if text else "a `match`"))
        try:
            return self._match_arms(node, env, scrutinee, result)
        finally:
            self._pc = saved_pc

    def _match_arms(self, node: dict, env: dict, scrutinee: Taint,
                    result: Taint) -> Taint:
        for arm in node.get("arms") or []:
            if not isinstance(arm, dict):
                result = _join(result, self.taint_of(arm, env))
                continue
            result = _join(result, self.taint_of(arm.get("pattern"), env))
            arm_env = env
            bind = arm.get("bind")
            if isinstance(bind, str) and bind:
                arm_env = dict(env)
                arm_env[bind] = scrutinee
            result = _join(result, self.taint_of(arm.get("body"), arm_env))
        return result

    def _union_children(self, node: dict, env: dict) -> Taint:
        result = CLEAN
        for key, value in node.items():
            if key in ("kind", "op", "name", "id", "method", "line", "src_line"):
                continue
            if key == "callee" and isinstance(value, dict) \
                    and value.get("kind") in ("var", "name"):
                # A directly-named callee is the call TARGET, not a value that
                # flows: `_callee_name` resolves it and `_taint_of_call` owns
                # the sink check, so this fallback is not even reached for one.
                # A COMPUTED callee is a different thing — `[f, g][i](x)`,
                # `(c ? f : g)(x)` — an ordinary expression that carries taint
                # and can nest a sink call of its own. Skipping the whole
                # `callee` slot dropped both (the `_calls_in` blind spot in the
                # same shape), so only the named form is skipped here.
                continue
            result = _join(result, self.taint_of(value, env))
        return result

    def _check_value_crossing(self, node: dict, callee: str) -> None:
        """The statement-emit arm's checks for an emission written as a VALUE.

        Issues #3122/#3128: `let r = emit svc.op(t)`, a nested `1 + (emit …)` and
        an `emit` in a ternary arm all lower to a bare call — the marker leaves no
        trace — so these crossings used to skip the receiver check and the
        `reaches` edge the statement arm records. The crossing is re-derived from
        the declaration (`_emission_callee`), and the checks are the arm's,
        applied per argument: a `secret`-carrying argument is refused
        unconditionally (G-SECRET), a `confidential` one is refused unless its
        position is a declared `Secret[T]` receiver (G-SECRET-FLOW, §7b), and the
        concrete origins the arguments carry are recorded on the audit surface.

        The one `secret` crossing that is ADMITTED is the §4b same-capability
        re-entry: handing the bound key back into an extern body of its own bound
        capability (`let k = emit complete(d); let r = emit echo(k)`). The callee
        there is exactly the emission whose return minted `secret`
        (`model.sources[callee] == SECRET_ORIGIN`), so it stands down as the
        statement arm's `model.sources` early return does.

        The outer call of an `emit` STATEMENT is skipped: its expression reaches
        here through `taint_of` too, and the statement arm is the one that owns
        its diagnostic and its return-inclusive recording."""
        if node is self._emit_stmt_node or not self._emission_callee(node):
            return
        args = self._emit_args or ()
        if not self.infer and self.enforce:
            # §4b: the bound capability's own body is the one receiver the bound
            # key may re-enter, so this is the one callee whose secret arguments
            # are admitted.
            bound_reentry = (
                self.model.sources.get(callee) == SECRET_ORIGIN)
            if not bound_reentry:
                for index, at in enumerate(args):
                    if _carries_secret(at):
                        self._refuse_secret(callee, "an emission crossing",
                                            index, at, node)
            receivers = self.model.secret_receivers.get(callee, set())
            for index, at in enumerate(args):
                if index not in receivers and _carries_confidential(at):
                    self._refuse_confidential(
                        callee,
                        "an emission crossing (a capability boundary without a "
                        "declared `Secret[T]` receiver)",
                        index, at, node)
        # the outbound edge the policy-gated tier reads: the origins the arguments
        # carry OUT across the boundary (the emission's return comes IN, and the
        # statement arm's return-inclusive union stays its own reading).
        real: set = set()
        for at in args:
            real |= {o for o in at.origins if _param_index(o) is None}
        if real:
            self.reaches |= real

    def _check_config_hand_off(self, child: str, fields, arg_taints,
                               node) -> None:
        """Issue #3132: a `spawn Child with { … }` config field is a receiver.

        The hand-off crosses a component boundary, and §7b says a `confidential`
        value crosses only at a receiver that declares it. A config field
        declared `Secret[T]` is such a receiver; a plain field is an undeclared
        one, so a `confidential` value supplied to it is refused at the hand-off
        rather than laundered into the child's ordinary data. A `secret` bound
        key is refused even at a declared `Secret[T]` field (A8 disjointness: the
        receiver admits `confidential` only). The `Untrusted[T]` twin is the same
        hand-off on the authority axis, already refused above through the child's
        inferred config signature."""
        if self.infer or not self.enforce:
            return
        declared = self.model.secret_config.get(child, frozenset())
        for index, cname in enumerate(fields):
            if index >= len(arg_taints):
                continue
            at = arg_taints[index]
            if _carries_secret(at):
                self._refuse_secret(f"{child}#config.{cname}",
                                    "a spawn config hand-off", None, at, node)
            elif cname not in declared and _carries_confidential(at):
                self._refuse_confidential(
                    f"{child}#config.{cname}", "a spawn config hand-off",
                    None, at, node)

    def _taint_of_state_access(self, name: str, node, env: dict) -> Taint:
        """A call whose receiver is a component-state world (Slice B3). Every such
        call is treated at the whole-container grain: a tainted argument is a WRITE
        that joins into the world's taint (methods run in unknown order, so the
        join over all writers is the only sound seed), and the call READS the
        world's accumulated taint (a `.get()` returns whatever any writer stored).
        Sound and coarse — precise element tracking is Slice E's runtime tag."""
        arg_taints = [self.taint_of(a, env) for a in (node.get("args") or [])]
        combined = CLEAN
        for t in arg_taints:
            combined = _join(combined, t)
        # issue #3840: a write a tainted branch decided stores that branch's
        # choice, so the world takes the control context even when every
        # argument is a literal. A method known to only read is left out.
        written = combined
        if node.get("method") not in _STATE_READ_METHODS:
            written = self._under_control(combined)
        if written.dirty:
            real = frozenset(o for o in written.origins if _param_index(o) is None)
            if real:
                write = Taint(real, written.via, branch={
                    o: n for o, n in written.branch.items() if o in real})
                self.state_writes[name] = _join(
                    self.state_writes.get(name, CLEAN), write)
        return _join(self.state_env.get(name, CLEAN), combined)

    def _is_unnameable(self, name: str) -> bool:
        """Whether an indirect-call callee resolves to no callable the checker can
        name (Slice B4): not a top-level fn/extern/service op/constructor, not a
        known signature, not a source/sink/declassifier, not a named fn value."""
        return (name not in self.known_callables
                and name not in self.signatures
                and name not in self.model.sinks
                and name not in self.model.sources
                and name not in self.model.declassifiers
                and name != "endorse")

    def _with_derivation(self, callee: str, result: Taint) -> Taint:
        """Add the origin a DECLARED derivation's result carries (issue #2695).

        ADDED to whatever the callee's return qualifier, signature, declared
        source or declassifier already minted, never in place of it: a derivation
        says the value was MADE FROM a retained one, and says nothing about the
        provenance or confidentiality the value also carries. Replacing the
        origin set here would launder G9 and G-SECRET-FLOW for any callable that
        combines `derives` with another qualifier, which is the defect this
        helper exists to prevent.

        A derivation callable is always a nameable callable, so the resolution
        above (`callee = resolved`) has already happened wherever this is
        reached; an unnameable indirect call is a different rule and never a
        derivation.
        """
        derivation = self.model.derivations.get(callee)
        if derivation is None:
            return result
        return _join(result, Taint({derivation.origin}, (f"{callee}()",)))

    def _taint_of_call(self, callee: str, args, env: dict, node,
                       indirect: bool = False) -> Taint:
        arg_taints = [self.taint_of(a, env) for a in args]
        # remember the outermost call's arguments so an enclosing `emit` records
        # the taint crossing the boundary (set last, so the outer call wins).
        self._emit_args = arg_taints
        # item 256 Slice 3: and the receiver positions the outermost call declares
        # `Secret[T]`, so the `emit` arm can admit a `confidential` argument that
        # lands on one. Resolved against the DIRECT callee (a required-service op
        # or extern named at this call site), never a runtime label.
        self._emit_secret_receivers = self.model.secret_receivers.get(callee, set())
        if self._call_log is not None:
            self._call_log.append((callee, node, arg_taints))

        # Slice B4: an indirect call `g(x)` where `g` names a known callable
        # (`let g = upper`) carries that callable's signature/sink; resolve it.
        resolved = self.fn_refs.get(callee, callee) if indirect else callee

        # item 256 (4a.2 kind 3): the unnameable indirect / `*` callable. A
        # first-class emitting callable revl cannot name must refuse a `secret`
        # argument INDEPENDENTLY of `any_sink` - what cannot be named cannot be
        # proven to re-emit through the bound capability, so it cannot be the 4b
        # same-capability re-entry. This fires even in a sink-free program (a bound
        # secret is itself the reason the flow walk is active).
        if (indirect and self._is_unnameable(resolved)
                and not self.infer and self.enforce):
            for index, at in enumerate(arg_taints):
                if _carries_secret(at):
                    self._refuse_secret(
                        "an unnameable callable",
                        "a first-class function value revl cannot name",
                        index, at, node)
                # item 256 Slice 3: an unnameable callable cannot DECLARE a
                # `Secret[T]` receiver (what cannot be named cannot be shown to
                # admit a confidential value), so a `confidential` argument to it
                # is a disclosure crossing with no declaration - refused (§7b).
                if _carries_confidential(at):
                    self._refuse_confidential(
                        "an unnameable callable",
                        "a first-class function value revl cannot name",
                        index, at, node)
        # Slice B4: an indirect call the checker cannot name is over-approximate.
        # When the program has a sink at all, every argument position is a sink
        # too (what cannot be named cannot be proven safe); this mirrors G4's `*`
        # for a first-class dispatch. A sink-free program keeps the argument
        # over-approximation off.
        #
        # The RESULT taint is not gated on `any_sink` (issue #3128): a closure
        # carries what it CAPTURED, and that capture is a value the emission
        # crossing has to see whether or not the program happens to declare an
        # authority sink. Gating the propagation let `let f = (x) => page;
        # let r = emit s.send(f("z"))` carry nothing into the send, so the
        # policy-gated tier recorded no edge in a sink-free composition. A
        # wider taint is the fail-closed direction: it can only refuse.
        if indirect and self._is_unnameable(resolved):
            if self.any_sink:
                kind = "an unnameable call (a first-class function value)"
                for index, at in enumerate(arg_taints):
                    if _authority_dirty(at):
                        self._on_sink("an unnamed callable", kind, index, at,
                                      node, ("a first-class function value",))
            # issue #3349: the same over-approximation for RETENTION. When the
            # program declares a persistence crossing at all, every argument of
            # an unnameable call is treated as reaching one: an expired
            # `Retained[T, P]` value passed as an ARGUMENT (the closure body's
            # own parameter is unqualified, so the direct sink check inside the
            # arrow never sees the origin) must be refused here, at the call.
            # The scope named is the declared persistence scope (sorted-first
            # when several are declared): the unnameable callee may write to
            # any of them, and the diagnostic must name a real one.
            if (not self.infer and self.enforce
                    and self.model.persistence_sinks
                    and self.model.retention_as_of is not None):
                _scopes = sorted(set(self.model.persistence_sinks.values()))
                for index, at in enumerate(arg_taints):
                    for _name in _retention_origins(at):
                        _pol = self.model.retention_policies.get(_name)
                        if _pol is not None and _pol.expired(
                                self.model.retention_as_of):
                            self._refuse_retention(
                                "an unnameable call (a first-class function value)",
                                _scopes[0], index, _pol, at, node)
            result = CLEAN
            for t in arg_taints:
                result = _join(result, t)
            # ... AND the callee VALUE's own taint, INDEPENDENT of `any_sink`. A
            # closure carries what it CAPTURED, and the capture is not an
            # argument: `let f = (x) => d` over an `Untrusted[Str]` `d`, then
            # `f("z")`, produced `d`'s value from clean arguments alone, so
            # `emit run(f("z"))` reached a `Trusted[Str]` shell sink with no
            # declassification (G9). The same carrier also hid a `Secret[T]`, a
            # capability-bound provider key and a `Retained[T, P]` value from a
            # sink-free program: the join used to sit inside the `any_sink`
            # branch, so a program whose only taint was `confidential`/`secret`
            # judged the call from its arguments alone. G-SECRET, G-SECRET-FLOW
            # and G-RETAIN are flow guarantees about the value, not about the
            # presence of an unrelated `Trusted[T]` declaration, so the callee
            # value joins here always. The binding already holds the join of the
            # arrow's free names (`_union_children` walks an arrow body), and an
            # arrow MINTED by a fn (`fn mk(d) -> (Str) -> Str { return (x) => d
            # }`) carries the same join out through `mk`'s return — so reading
            # the binding here covers both shapes with one join, and stays exact
            # for a closure whose captured values are clean.
            result = _join(result, env.get(callee, CLEAN))
            if result.dirty:
                result = Taint(result.origins, result.via + (f"{callee}()",),
                               branch=result.branch)
            return result

        callee = resolved

        # item 256 Slice 3 (§7b): a `confidential` argument reaching a REAL extern
        # host call is a disclosure crossing (a log, a serialization, an LLM
        # prompt) UNLESS the extern declares a `Secret[T]` receiver at this
        # position. Checked HERE, before the `model.sources` early return below, so
        # a confidential value handed to a bound emission (itself a `model.*`
        # source that returns early) is still refused - the bound-key §4b
        # same-capability re-emission admits a `secret` value back into its own
        # emission, never a `confidential` one (the two rules never cross). The
        # `secret` refusal stays AFTER the sources return, so §4b keeps admitting
        # the bound key's own re-entry.
        if (not self.infer and self.enforce
                and callee in self.model.extern_names):
            receivers = self.model.secret_receivers.get(callee, set())
            for index, at in enumerate(arg_taints):
                if _carries_confidential(at) and index not in receivers:
                    self._refuse_confidential(
                        callee, "an extern host call (a disclosure sink)",
                        index, at, node)

        # item 514: the ORIGIN CEILING. A confidentiality origin reaching a
        # `model.*` crossing is judged against the `route model` block of the
        # action it crossed from. Checked HERE, in the same position as the
        # disclosure crossing above and BEFORE the `model.sources` early
        # return, for the same reason: a `model.*` extern is itself a source
        # under strict mode and would otherwise return before its own argument
        # was judged.
        #
        # This fires on the residue the item-256 rule admits. A confidential
        # value crossing to an UNDECLARED receiver was already refused above
        # with G-SECRET-FLOW; what reaches here is the value a declared
        # `Secret[T]` receiver admits, which is exactly the hole item 514
        # names - the receiver declaration says the crossing may RECEIVE a
        # confidential value and says nothing whatever about where the model
        # behind it runs.
        _mcap = self.model.model_crossings.get(callee)
        if _mcap is not None:
            self._on_model_crossing(callee, _mcap, arg_taints, node, (callee,))
            self._check_model_ceiling(callee, _mcap, arg_taints, node)
            self._check_model_reach(callee, _mcap, node)

        # item 472: a retained value reaching a PERSISTENCE SINK. Checked in the
        # same position as the disclosure crossing above, and before the
        # `model.sources` early return, so a crossing that is both a persistence
        # sink and a source refuses on the way IN rather than minting its own
        # origin and returning. The scope is read off the crossing's declared
        # capability (`retention.PERSISTENCE_SINK_SCOPES`), never off an author
        # qualifier - the side that owns the store is the side that knows it is
        # one. Only an EXPIRED policy refuses; a declared legal hold overrides
        # the deadline inside `RetentionPolicy.expired`.
        _scope = self.model.persistence_sinks.get(callee)
        if _scope is not None:
            # issue #1983: the write half of the resource fixpoint. A value
            # crossing INTO a declared persistence resource is recorded against
            # that resource, so a later read of it — through a DIFFERENT extern of
            # the same scope, whose declared return says nothing — mints the
            # origin back (`_mint_reload`) instead of laundering it.
            self._record_scope_write(_scope, callee, arg_taints, (callee,))
        if _scope is not None and self.model.retention_as_of is not None:
            if self.infer:
                # record the reach on the ENCLOSING callable's signature, so a
                # caller that never names this sink — a service operation whose
                # provider body owns it — is still refused (item 472 follow-up).
                self._on_persistence(callee, _scope, arg_taints, node, (callee,))
            elif self.enforce:
                for index, at in enumerate(arg_taints):
                    for _name in _retention_origins(at):
                        _pol = self.model.retention_policies.get(_name)
                        if _pol is not None and _pol.expired(
                                self.model.retention_as_of):
                            self._refuse_retention(callee, _scope, index, _pol,
                                                   at, node)

        # sink checks (both tiers): a directly-declared `Trusted[T]` parameter,
        # and a parameter a callee's inferred signature reaches transitively.
        self._check_sinks(callee, arg_taints, node)
        self._check_declassifier_reach(callee, arg_taints, node)

        # issue #3470: a `confidential` (`Secret[T]`) argument may enter a
        # callable ONLY through a parameter declared `Secret[T]`
        # (`model.confidential_params`). Passing it to a plain `T` parameter
        # used to drop the origin at the call, so a one-line helper fn between
        # the secret and a disclosure sink compiled. Refuse at the call site,
        # naming the callee and — when the callee's inferred signature reaches
        # one — the sink the value would reach inside it.
        if (not self.infer and self.enforce
                # externs, endorse/declassifiers and emission crossings have
                # their own sink-kind refusals with their own messages; this
                # check covers only plain user fns and provide methods.
                and callee not in self.model.extern_names
                and callee != "endorse"
                and callee not in self.model.declassifiers
                and not self._emission_callee(node)):
            declared_conf = self.model.confidential_params.get(callee) or {}
            sig = self.signatures.get(callee)
            for index, at in enumerate(arg_taints):
                if not _carries_confidential(at) or index in declared_conf:
                    continue
                sink_note = ""
                if sig is not None:
                    hit = sig.reaches_sink.get(index)
                    if hit is not None:
                        sink_note = (f", and `{callee}`'s parameter {index + 1} "
                                     f"reaches the disclosure sink `{hit[0]}` "
                                     f"inside its body")
                self._refuse_confidential(
                    callee,
                    f"a plain parameter of `{callee}` (its type carries no "
                    f"`Secret[T]` qualifier){sink_note}",
                    index, at, node)

        # item 472 follow-up: the same retention refusal THROUGH a call. The
        # direct lookup above finds a sink the CALLER names; this finds one the
        # CALLEE's body reaches. A service operation is the case that matters: its
        # interface parameter is unqualified (nothing else can cross a unit
        # boundary) and its provider owns the store, so without this the guarantee
        # is argument-blind at exactly the boundary it exists to police. The
        # `via` chain names the seam so the diagnostic shows where it went.
        if (not self.infer and self.enforce
                and self.model.retention_as_of is not None):
            _sig = self.signatures.get(callee)
            for _index, (_sink, _sscope, _via) in (
                    _sig.persists_at.items() if _sig else ()):
                if _index >= len(arg_taints):
                    continue
                _at = arg_taints[_index]
                for _name in _retention_origins(_at):
                    _pol = self.model.retention_policies.get(_name)
                    if _pol is not None and _pol.expired(
                            self.model.retention_as_of):
                        self._refuse_retention(_sink, _sscope, _index, _pol, _at,
                                               node, internal_via=_via)

        # a taint source (declared `Untrusted[T]` return): mint its origin
        if callee in self.model.sources:
            origin = self.model.sources[callee]
            also = self.model.source_also.get(callee, frozenset())
            return self._with_derivation(
                callee, Taint(frozenset({origin}) | also, (f"{callee}()",)))

        # the scoped `endorse[<origin>]` declassifier (Slice C): the downgrade is
        # granted only where the enclosing declaration declared the slot, its
        # reason lands on the audit surface, and the origin token feeds
        # `audit --diff` / `may not declassify` policy exactly as before.
        if callee == "endorse":
            return self._endorse(node, arg_taints)

        # a declassifier (verified-fn parser): clean. Record the origins it
        # downgrades onto the audit surface (Decision 5) — a `declassify:` token
        # an auditor and `revl audit --diff` can see. Only real origins are
        # recorded; inference markers are internal bookkeeping.
        if callee in self.model.declassifiers:
            # item 256 (4a.3): a `verified fn` returning `Trusted[T]` does NOT
            # launder a `secret`-carrying argument - the parser-declassifier clean
            # is SKIPPED for the bound key and the crossing is refused. There is no
            # declassifier for a bound provider key, verified-fn or otherwise.
            # Issue #3113: it does NOT launder a `confidential` argument either.
            # The parser declassifier is a G9 downgrade for the `untrusted`
            # authority origin, not a §7c downgrade for `confidential`: without
            # this check a one-line identity `verified fn wash(x) -> Trusted[Str]`
            # cleared a `Secret[T]` payment token and the value reached a log or
            # an LLM prompt with no declared, audited `endorse[confidential]`.
            # A `confidential` value downgrades ONLY at that declared slot, so
            # the crossing is refused here exactly as the bound key is.
            if not self.infer and self.enforce:
                for index, at in enumerate(arg_taints):
                    if _carries_secret(at):
                        self._refuse_secret(callee, "a verified-fn declassifier",
                                            index, at, node)
                    if _carries_confidential(at):
                        self._refuse_confidential(
                            callee, "a verified-fn declassifier", index, at, node)
            if self.infer:
                self._on_declassifier(callee, arg_taints, ())
            for t in arg_taints:
                self.declassified |= {o for o in t.origins if _param_index(o) is None}
            return self._with_derivation(callee, CLEAN)

        # a callable with an inferred signature (a top-level fn or a provide
        # method): propagate precisely — the result carries the taint of exactly
        # the arguments that flow to the return, plus the origins the body mints.
        sig = self.signatures.get(callee)
        if sig is not None:
            origins: frozenset = frozenset(sig.mints)
            via: tuple = (f"{callee}()",) if sig.mints else ()
            # issue #3840: which origins the result carries only because a
            # branch condition inside the callee read them, and which as data.
            # `flows_to_return` holds both kinds; the split is for the message.
            direct: set = {o for o in sig.mints if sig.branch_note(o) is None}
            branch: dict = {o: sig.branch_note(o) for o in sig.mints
                            if sig.branch_note(o) is not None}
            branch_via: tuple = ()
            for index in sorted(sig.flows_to_return | set(sig.endorsed)):
                if index >= len(arg_taints) or not arg_taints[index].dirty:
                    continue
                # item 249, Finding 1: every way this parameter reaches the
                # return. Unendorsed, it contributes the argument's whole taint.
                # As the result of the callee's scoped `endorse[<origin>]`, it
                # contributes the argument minus the origins that endorse
                # cleared: the matching-origin case (`endorse[web]` over a `web`
                # argument) cancels to clean, a cross-origin argument (`fs`,
                # `secret`, ...) is unaffected and still propagates to the sink.
                # The subtraction belongs to the endorsed path alone, so a
                # callee that endorses its parameter and returns the parameter
                # clears nothing.
                paths: list = []
                if index in sig.flows_to_return:
                    paths.append((_param_marker(index),
                                  arg_taints[index].origins))
                for cleared in sorted(sig.endorsed.get(index, ()), key=sorted):
                    # in inference the argument may be THIS body's own
                    # parameter: its seed for a cleared origin is cleared too
                    paths.append((_endorsed_marker(index, cleared), frozenset(
                        o for o in arg_taints[index].origins
                        if o not in cleared
                        and (_seed_parts(o) or (None, None))[1] not in cleared)))
                for marker, contributed in paths:
                    if not contributed:
                        continue
                    origins = origins | contributed
                    note = sig.branch_note(marker)
                    if note is None:
                        # an origin the argument itself only carries through a
                        # branch stays branch-only across a data flow
                        for o in contributed:
                            inner = arg_taints[index].branch.get(o)
                            if inner is None:
                                direct.add(o)
                            else:
                                branch.setdefault(o, inner)
                        if not via:
                            via = arg_taints[index].via + (f"{callee}()",)
                    else:
                        for o in contributed:
                            branch.setdefault(o, note)
                        if not branch_via:
                            branch_via = (arg_taints[index].via
                                          + (note, f"{callee}()"))
            branch = {o: n for o, n in branch.items() if o not in direct}
            return self._with_derivation(
                callee, Taint(origins, via or branch_via, branch=branch))

        # item 256 (4a.2 kind 2): a plain (non-declared-sink, non-source) extern
        # call is a host crossing. A `secret`-carrying argument to it is refused -
        # an ordinary extern that is neither the same bound capability's re-entry
        # (which returned above via `model.sources`) nor an emit still must not
        # receive the bound key. Gated on a REAL extern name, so a builtin
        # constructor (`Ok`/`Some`) merely nests the secret and is caught at the
        # container's own crossing (kind 5), not here.
        if (not self.infer and self.enforce
                and callee in self.model.extern_names):
            for index, at in enumerate(arg_taints):
                if _carries_secret(at):
                    self._refuse_secret(callee, "an extern host call", index, at,
                                        node)
                    # the `confidential` disclosure refusal for this same crossing
                    # ran earlier (before the `model.sources` early return), so a
                    # bound emission that returns early is still fenced. The
                    # DISJOINTNESS (A8): a `secret` bound key is refused here even
                    # at a `Secret[T]` receiver position - the receiver admits
                    # `confidential` only, never `secret`.

        # an ordinary opaque call (an extern with no declared source, a builtin):
        # the result is tainted iff any argument is — the static
        # over-approximation, biased to refusing, never clean (no-false-clean).
        result = CLEAN
        for t in arg_taints:
            result = _join(result, t)
        if result.dirty:
            # a one-payload builtin wrapper keeps its payload's record shape, so
            # the binder a `match` arm unwraps it into is field-granular too.
            fields = (result.fields
                      if callee in _PAYLOAD_WRAPPERS and len(arg_taints) == 1
                      else {})
            result = Taint(result.origins, result.via + (f"{callee}()",),
                           fields, result.branch)
        return self._with_derivation(callee, result)

    # -- statement / block walk ------------------------------------------------
    def run(self, body, env: dict) -> None:
        if isinstance(body, list):
            for stmt in body:
                self._stmt(stmt, env)
        else:
            self._stmt(body, env)

    def _stmt(self, stmt, env: dict) -> None:
        if isinstance(stmt, list):
            for item in stmt:
                self._stmt(item, env)
            return
        if not isinstance(stmt, dict):
            return
        step = stmt.get("step")
        if step == "let":
            value = stmt.get("value")
            env[stmt["name"]] = self.taint_of(value, env)
            self._note_fn_ref(stmt.get("name"), value)
            if _TRY_TEMP_RE.match(stmt["name"]):
                self._try_text[stmt["name"]] = _cond_text(value)
            return
        if step == "assign":
            # a `var` reassignment carries taint across the binding (and, inside a
            # loop, across the back edge — the loop fixpoint below re-walks until
            # the joined environment stabilises). An assignment under a tainted
            # branch condition is a choice that condition made, so the binding
            # takes the conditions of its enclosing blocks too (issue #3840).
            value = stmt.get("value")
            env[stmt["name"]] = self._under_control(
                self.taint_of(value, env), leaves=False)
            self._note_fn_ref(stmt.get("name"), value)
            return
        if step in ("break", "continue"):
            # issue #3840: the rest of the loop body runs only when the
            # conditions this exit sits under went the other way.
            self._loop_pc = _join(self._loop_pc, self._pc)
            return
        if step == "let_pattern":
            # a destructuring `let`: each name is a part of the value, so it
            # carries the value's taint (issue #3190, the `let` sibling of the
            # match binder). A record pattern reads each field's own taint when
            # the record shape is known, exactly as a field read does; a list
            # pattern binds elements and the rest, each the whole list's taint.
            value = self.taint_of(stmt.get("value"), env)
            whole = Taint(value.origins, value.via, branch=value.branch)
            record = stmt.get("pattern") == "record"
            for name in stmt.get("names") or []:
                if isinstance(name, str):
                    env[name] = (value.fields[name]
                                 if record and name in value.fields else whole)
                    self.fn_refs.pop(name, None)
            rest = stmt.get("rest")
            if isinstance(rest, str):
                env[rest] = whole
                self.fn_refs.pop(rest, None)
            return
        if step in ("while", "for"):
            self._loop(stmt, env)
            return
        if step == "if":
            self._if(stmt, env)
            return
        if step in ("return", "emit", "expr", "fail"):
            self._emit_args = None
            expr = stmt.get("expr") or stmt.get("value")
            if step == "fail":
                # a `fail` step carries its message at `message`, not at
                # `expr`/`value`; without this the walk never saw the value
                # the error text is built from (issue #3141).
                expr = stmt.get("message") or expr
            # issue #3122: the statement arm owns an `emit` statement's checks, so
            # the value-form check stands down for exactly this node (its nested
            # argument expressions are ordinary value positions and stay checked).
            self._emit_stmt_node = expr if step == "emit" else None
            result = self.taint_of(expr, env)
            self._emit_stmt_node = None
            if step == "return":
                # issue #3840: WHICH `return` runs is decided by the branch
                # conditions it sits under and by every conditional `return`
                # before it, so the returned value carries their taint: a
                # helper that only returns literals still hands its caller a
                # value its untrusted argument chose. Every statement after
                # this one runs only when those conditions went the other way.
                result = self._under_control(result)
                self._exit_pc = _join(self._exit_pc,
                                      _join(self._pc, self._loop_pc))
            if step == "return" and self.infer:
                # inference mode: the return value's taint (parameter markers
                # and minted origins) feeds `flows_to_return` and `mints`.
                self.return_taint = _join(self.return_taint, result)
            if (step == "return" and self.provide_return
                    and self.enforce and not self.infer
                    and _carries_secret(result)):
                # item 256 (4a.2 kind 4): a `provide` method returning a
                # `secret`-carrying value hands the bound key across the service /
                # MCP bridge. Refused at the method return (the crossing is the
                # return, not an `emit` or an extern call).
                self._refuse_secret("this provide method",
                                    "a provide-method return across the "
                                    "service / MCP bridge", None, result, stmt)
            if (step == "return" and self.provide_return
                    and self.enforce and not self.infer
                    and _carries_confidential(result)):
                # item 256 Slice 3 (§7b): an MCP tool return is a disclosure sink.
                # A `provide` method returning a `confidential` value hands it
                # across the service / MCP bridge to a client that never declared
                # a `Secret[T]` receiver, so it is refused. (Route the value to a
                # declared `Secret[T]` receiver, or endorse it, before returning.)
                self._refuse_confidential(
                    "this provide method",
                    "a provide-method return across the service / MCP bridge "
                    "(an MCP tool return, or a placement-seam reply - the Err "
                    "half of a Result included, which is marshalled BY VALUE "
                    "like any other return)", None, result, stmt)
            if step == "fail" and self.enforce and not self.infer:
                # issue #3141: a `fail` step's message is recorded on the
                # FAILED fiber and read back as the error text of
                # `revl_load` / `revl_state` (and prints in the run trace), so
                # it is a DISCLOSURE SINK. The runtime funnels the built
                # message through `confidential.redact_text` as a backstop;
                # this rule refuses the statically visible form so an author
                # cannot write the disclosure in the first place. A value
                # DERIVED from a secret is refused too: the taint join carries
                # the origin through the expression, and redacting the
                # registered value out of a reformatted sentence is not
                # guaranteed (a case fold or truncation is a different string).
                if _carries_secret(result):
                    self._refuse_secret(
                        "this fail step",
                        "the error text a failed activation reports to the "
                        "caller", None, result, stmt)
                if _carries_confidential(result):
                    self._refuse_confidential(
                        "this fail step",
                        "the error text a failed activation reports to the "
                        "caller (`revl_load`, `revl_state`, the run trace)",
                        None, result, stmt)
            if step == "emit":
                self._emit_crossing(result, stmt)
                # the step's `compensate` slot is a crossing too: it runs on an
                # abort, as a bare host call, with the values it captured
                # (issue #3180). Walked through the same sink and crossing
                # checks as the forward call, and its real origins reach the
                # same edges. The step's own `with` edge covers it, as the
                # approval floor in `lower.py` (`_compensate_crossings`) reads.
                compensate = stmt.get("compensate")
                if compensate is not None:
                    self._compensate_crossings(compensate, stmt, env)
            return
        # any other statement shape: walk every child so nested calls (and their
        # sink checks) are visited, and any nested block threads the same env.
        for key, value in stmt.items():
            if key in ("step", "name", "kind"):
                continue
            if step == "provide" and key == "methods" and isinstance(value, list):
                # the whole-component walk (the config pseudo-callable) reaches
                # every method through here. Each method is its own body: a
                # conditional `return` in one decides nothing in the next, so
                # the control context starts over for each (issue #3840).
                for method in value:
                    saved = (self._pc, self._exit_pc, self._loop_pc)
                    self._stmt(method, env)
                    self._pc, self._exit_pc, self._loop_pc = saved
                continue
            if isinstance(value, list):
                self._stmt(value, env)
            elif isinstance(value, dict):
                if value.get("step") is not None:
                    self._stmt(value, env)
                else:
                    self.taint_of(value, env)

    def _compensate_crossings(self, compensate, stmt: dict, env: dict) -> None:
        """The `compensate` slot of an `emit` step (issue #3180). The slot is
        walked once with `taint_of`, which checks every sink in it; the whole
        slot's taint then crosses as one emission (the reach edges and the
        bound-key rule), and EACH crossing call inside it (an extern, or an
        operation called on a receiver) gets the emission-crossing rules for
        its own arguments and its own declared `Secret[T]` receivers. A
        compensation is a bare host call that may nest other crossings, so
        the outermost call's receivers do not admit an inner call's
        argument."""
        self._call_log = []
        try:
            whole = self.taint_of(compensate, env)
            calls = self._call_log
        finally:
            self._call_log = None
        self._emit_args = None
        self._emit_secret_receivers = set()
        self._emit_crossing(whole, stmt)
        for callee, node, arg_taints in calls:
            if node is not compensate \
                    and not self._is_crossing_call(callee, node):
                continue
            self._emit_args = arg_taints
            self._emit_secret_receivers = self.model.secret_receivers.get(
                callee, set())
            self._emit_crossing(CLEAN, stmt)

    def _is_crossing_call(self, callee: str, node) -> bool:
        """Whether a call node nested in a `compensate` slot crosses the
        boundary: a host extern, or an operation called on a required
        receiver (a `target`) that is not a component state world. A pure fn
        or a builtin constructor does not, and neither does a call off a
        spawn handle, which the forward call of an `emit` step admits with a
        `Secret[T]` argument too. The slot's outermost call is judged
        whatever it names, as the forward call of the step is.

        Reads the lowered call node's fields, as `lower._is_emission_call`
        does; the two answer different questions (that one needs the
        lowering `Env`, this one the `TaintModel`), so neither imports the
        other (see tests/fixtures/vocabulary_mirror_ledger.json)."""
        if not isinstance(node, dict):
            return False
        if node.get("kind") == "fn":
            return callee in self.model.extern_names
        target = node.get("target")
        if node.get("kind") == "call" and isinstance(target, dict) \
                and isinstance(node.get("method"), str):
            tname = target.get("id") or target.get("name")
            return tname not in (self.state_names or ())
        return False

    def _emit_crossing(self, result: Taint, stmt: dict) -> None:
        """The crossing checks of one `emit` call: the forward call, or the
        call in the step's `compensate` slot. `result` is the call's taint;
        `self._emit_args` and `self._emit_secret_receivers` hold the
        outermost call's argument taints and declared `Secret[T]` receiver
        positions, as `_taint_of_call` left them."""
        # the taint crossing the boundary here (Decision 5): the emission's
        # return AND the arguments it carries outward — a value-passing send
        # returns clean but still exfiltrates its tainted argument.
        outbound = result
        for at in (self._emit_args or ()):
            outbound = _join(outbound, at)
        real = {o for o in outbound.origins if _param_index(o) is None}
        # item 256 (4a.2 kind 1): the emit arm. A `secret`-carrying value
        # crossing an emission is refused here rather than merely recorded -
        # this is the model-prompt / outbound-send crossing. The 4b
        # same-capability re-emission never reaches this arm: the bound key
        # is a host-scope local handed straight to the provider call inside
        # the extern body (never a revl value), and a re-entry into the
        # bound extern returns via `model.sources` before any emit records
        # its argument. So a `secret` reaching the emit arm is always an
        # exfiltration to a crossing that is not the bound body itself.
        if (SECRET_ORIGIN in real and self.enforce and not self.infer):
            self._refuse_secret("this emission",
                                "an emission crossing", None,
                                outbound, stmt)
        # item 256 Slice 3 (§7b): the emission crossing for a `Secret[T]`
        # value - an LLM prompt (an argument to a `model.*` emission), an
        # un-approved realm crossing, or a capability-boundary crossing
        # whose receiver did not declare `Secret[T]`. A `confidential`
        # argument landing on a declared `Secret[T]` receiver position is
        # ADMITTED (that is the ONE crossing that does not refuse); every
        # other unadmitted `confidential` value crossing here is refused.
        if self.enforce and not self.infer:
            receivers = self._emit_secret_receivers or set()
            unadmitted = CLEAN
            for i, at in enumerate(self._emit_args or ()):
                if i not in receivers and _carries_confidential(at):
                    unadmitted = _join(unadmitted, at)
            if CONFIDENTIAL_ORIGIN in unadmitted.origins:
                self._refuse_confidential(
                    "this emission",
                    "an emission crossing (an LLM prompt / a capability "
                    "boundary without a declared `Secret[T]` receiver)",
                    None, unadmitted, stmt)
        if real:
            # An *absolute-refusal* sink already raised above; what remains
            # is the policy-gated tier (e.g. web-taint into `send.*`) —
            # recorded, so `audit --diff` sees the exfiltration edge widen.
            self.reaches |= real
            # Slice D (D2): if this tainted send is approval-covered
            # (`with a`), remember the scope so `<origin>-taint may not
            # reach <cap> without approval` admits the approved flow.
            approval = stmt.get("approval")
            if isinstance(approval, dict) and approval.get("capability"):
                self.reach_approvals.add(approval["capability"])

    def _note_fn_ref(self, name, value) -> None:
        """Record `let <name> = <var:known-callable>` (Slice B4), so a later
        indirect call `name(x)` carries the referenced callable's signature. Only
        a bare reference to a NAMEABLE callable is tracked; a closure or an
        unresolved value stays unnameable (and is over-approximated at the call)."""
        if not isinstance(name, str) or not isinstance(value, dict):
            return
        if value.get("kind") in ("var", "name"):
            ref = value.get("name") or value.get("id")
            if isinstance(ref, str) and not self._is_unnameable(ref):
                self.fn_refs[name] = ref
            else:
                self.fn_refs.pop(name, None)
        else:
            self.fn_refs.pop(name, None)

    def _if(self, stmt, env: dict) -> None:
        """An `if` statement walked branch by branch (issue #3232): each arm
        runs on its OWN copy of the environment, and the merge point JOINS
        every binding across the arms and the fall-through — a branch
        assignment must never overwrite a variable's taint, or a value tainted
        on one path would reach a sink as clean on the other. The fall-through
        entry env is one of the joined paths (it is the only path past an
        if-without-else; with an else it is idempotent, since both arms start
        from copies of it and `_join` is idempotent). `fn_refs` joins the same
        way, keeping a reference only when every path agrees on it, so an
        indirect call off a branch-bound name stays over-approximated."""
        cond = stmt.get("cond")
        # visit the condition's sinks, and keep its taint: it is the control
        # context of both arms (issue #3840)
        cond_taint = self.taint_of(cond, env) if cond is not None else CLEAN
        saved_pc = self._pc
        if cond_taint.dirty:
            self._pc = _join(saved_pc, self._branch_taint(
                cond_taint, cond, self._if_note(cond)))
        paths = [dict(env)]
        ref_paths = [dict(self.fn_refs)]
        for slot in ("then", "else"):
            body = stmt.get(slot)
            if not body:
                continue
            branch_env = dict(env)
            saved_refs = self.fn_refs
            self.fn_refs = dict(saved_refs)
            try:
                self.run(body, branch_env)
            finally:
                branch_refs = self.fn_refs
                self.fn_refs = saved_refs
            paths.append(branch_env)
            ref_paths.append(branch_refs)
        self._pc = saved_pc
        merged: dict = {}
        for path in paths:
            for key, value in path.items():
                old = merged.get(key)
                merged[key] = value if old is None else _join(old, value)
        merged_refs: dict = {}
        for name in {n for refs in ref_paths for n in refs}:
            values = {refs[name] for refs in ref_paths if name in refs}
            if len(values) == 1:
                (only,) = values
                if only is not None:
                    merged_refs[name] = only
        env.clear()
        env.update(merged)
        self.fn_refs = merged_refs

    def _loop(self, stmt, env: dict) -> None:
        """A `while`/`for` body walked to a fixed point (Slice B3, body-local back
        edges): a binding rebound to a tainted value on the back edge must be seen
        tainted on its reads, not clean on the first pass. Iterate the body,
        JOINING the environment across passes (a may-analysis over the loop), until
        no binding's taint grows — monotone over the finite lattice, so it stops."""
        body = stmt.get("body") or []
        is_for = stmt.get("step") == "for"
        head = CLEAN
        if is_for:
            # the loop variable carries the iterable's element taint (coarse: the
            # iterable's join), so a tainted collection taints every iteration.
            head = self.taint_of(stmt.get("iterable"), env)
            if stmt.get("bind"):
                env[stmt["bind"]] = head
        # issue #3840: the loop head is a branch condition. How often the body
        # runs is decided by the `while` condition, or by the length of the
        # `for` iterable, so what the body assigns or returns carries that
        # taint. A `break`/`continue` inside adds its own conditions for the
        # rest of the body (`_loop_pc`), which ends with the loop. The `while`
        # condition is read again on every pass: the body may taint what it
        # reads. Growth of the control context is growth of the fixed point,
        # as a binding's is.
        saved_pc, saved_loop = self._pc, self._loop_pc
        merged = dict(env)
        bound = 2 * (len(body) + 1) + 4 + len(env)
        while bound > 0:
            bound -= 1
            trial = dict(merged)
            if is_for:
                text = _cond_text(stmt.get("iterable"))
                what = (f"the `for` loop over `{text}`" if text
                        else "a `for` loop")
            else:
                # visits the condition's sinks too
                head = self.taint_of(stmt.get("cond"), trial)
                text = _cond_text(stmt.get("cond"))
                what = (f"the loop condition `{text}`" if text
                        else "a loop condition")
            self._pc = (_join(saved_pc, self._branch_taint(head, None, what))
                        if head.dirty else saved_pc)
            before = (self._loop_pc.origins, self._exit_pc.origins)
            self.run(body, trial)
            grew = before != (self._loop_pc.origins, self._exit_pc.origins)
            for key, value in trial.items():
                old = merged.get(key)
                joined = value if old is None else _join(old, value)
                if old is None or joined.origins != old.origins:
                    merged[key] = joined
                    grew = True
            if not grew:
                break
        self._pc, self._loop_pc = saved_pc, saved_loop
        env.update(merged)


def _declared_param_origins(model: TaintModel, key: str) -> dict[int, frozenset]:
    """The origins a callable's DECLARED parameter qualifiers put on its
    parameters inside its own body, keyed by parameter index.

    Three qualifiers seed taint here, and each must, for the same reason: the
    qualifier states what the value IS, so the body has to see it. `Untrusted[T]`
    seeds its provenance origin (landed, item 249); `Secret[T]` seeds
    `confidential` (item 256 Slice 3). The `Secret[T]` case is the one that used
    to be missing: `secret_receivers` is consulted only at the CALL SITE, to admit
    the crossing, and the qualifier was then stripped — so the receiver's own body
    saw a bare `Str` with empty taint and could hand it to a log, an LLM prompt or
    `fs.write` with no `endorse` and no audit token. A declared receiver is
    authorised to RECEIVE the value, never to disclose it onward."""
    origins: dict[int, frozenset] = {}
    for index, origin in (model.untrusted_params.get(key) or {}).items():
        origins[index] = origins.get(index, frozenset()) | {origin}
    for index, origin in (model.confidential_params.get(key) or {}).items():
        origins[index] = origins.get(index, frozenset()) | {origin}
    # item 472: `Retained[T, P]` seeds `retained:P` for the third instance of the
    # same reason. A declared receiver of a retained value is authorised to
    # RECEIVE it, never to persist it onward past its deadline; without this the
    # receiver's own body saw a bare `T` with empty taint and could hand it to a
    # durable store with no refusal anywhere.
    for index, origin in (model.retained_params.get(key) or {}).items():
        origins[index] = origins.get(index, frozenset()) | {origin}
    return origins


def _seed_param_env(model: TaintModel, key: str, params, env: dict) -> None:
    """Seed a body's environment from its declared parameter qualifiers."""
    seeded = _declared_param_origins(model, key)
    for i, param in enumerate(params or []):
        pname = param["name"] if isinstance(param, dict) else param
        if i in seeded:
            env[pname] = Taint(seeded[i], (pname,))


def _shadow_state_names(params, state_names: frozenset, env: dict) -> None:
    """A method parameter named like a component state world hides it for the
    whole body. Bind it, so a bare read of that name is the parameter and not
    the world; a parameter its declared qualifier already seeded is kept."""
    for pname in _param_names(params):
        if pname in state_names:
            env.setdefault(pname, CLEAN)


def _param_names(params) -> list[str]:
    """Parameter names from a lowered param list (dicts for fns, bare strings
    for provide methods)."""
    return [p["name"] if isinstance(p, dict) else p for p in (params or [])]


def secret_config_fields(comp) -> frozenset:
    """The config field names a lowered IR component declares `Secret[T]`.

    Read off `config[i]["secret"]`, the stamp `extract_and_normalize` leaves and
    the emitters already read — one declaration, no second IR key."""
    if not isinstance(comp, dict):
        return frozenset()
    return frozenset(
        f["name"] for f in (comp.get("config") or ())
        if isinstance(f, dict) and f.get("secret") and f.get("name"))


def component_config_order(components) -> dict:
    """`{component name: (field names, in declaration order)}` — the positional
    reading a spawn-config hand-off is checked against. Empty for a composition
    whose components declare no config, so those programs are untouched."""
    order: dict = {}
    for comp in components or ():
        fields = tuple(f["name"] for f in (comp.get("config") or ())
                       if isinstance(f, dict) and f.get("name"))
        if fields and comp.get("name"):
            order[comp["name"]] = fields
    return order


def _callables(fns, components, filename: str):
    """Every callable whose body inference walks (Slice B): top-level fns and
    component provide methods. Yields `(qualname, key, params, body, source,
    line)`, where `key` is the name a call site resolves to (the fn name or, for
    a provide method, the service operation name) and `qualname` is the human
    name for the diagnostic chain (`Component.method`).

    Plus one SYNTHETIC callable per component that declares config: the
    component's whole body under the key `<Component>#config`, whose parameters
    are its config fields. Inference over it answers "which config field of this
    component reaches a sink", which is what a `spawn C with { … }` hand-off
    needs to judge its arguments — the same question, and the same machinery, a
    service-operation hand-off already uses. The `#` keeps the key out of every
    real callable namespace."""
    for fn in fns:
        yield (fn["name"], fn["name"], _param_names(fn.get("params")),
               fn.get("body") or [], fn.get("source") or filename,
               fn.get("line") or 0, frozenset(), None)
    for comp in components:
        source = comp.get("source") or filename
        cname = comp.get("name") or "?"
        # the component's `Secret[T]` config fields travel with its methods, so
        # inference mints `confidential` into a method's signature exactly as
        # the refusal pass does.
        secret_config = secret_config_fields(comp)
        for step in comp.get("body") or []:
            if not isinstance(step, dict) or step.get("step") != "provide":
                continue
            for method in step.get("methods") or []:
                mname = method.get("name")
                yield (f"{cname}.{mname}", mname,
                       _param_names(method.get("params")),
                       method.get("body") or [], source, method.get("line") or 0,
                       secret_config, None)
        config_fields = tuple(f["name"] for f in (comp.get("config") or ())
                              if isinstance(f, dict) and f.get("name"))
        if config_fields:
            yield (f"{cname}.config", f"{cname}#config", list(config_fields),
                   comp.get("body") or [], source, comp.get("line") or 0,
                   secret_config, config_fields)


# constructor / builtin callables that may appear as a bare callee but are not a
# user fn — nameable, so never over-approximated as an unnameable indirect call.
_BUILTIN_CALLABLE_NAMES = frozenset({"Ok", "Err", "Some", "None", "endorse"})

# the builtin constructors that wrap exactly one payload: their value carries the
# payload's per-field taint through to the binder of a `match` arm.
_PAYLOAD_WRAPPERS = frozenset({"Ok", "Err", "Some"})


def _known_callables(program, fns, components, model: TaintModel) -> frozenset:
    """Every name that resolves to a callable the checker can NAME (Slice B4):
    top-level fns, externs, service operations, constructors, and everything the
    taint model already knows. A `var`-callee outside this set (and unresolved by
    a fn-value binding) is an unnameable indirect call, over-approximated as a
    sink on every argument when the program has any sink at all, and its callee
    VALUE's taint always joins the result so a closure's capture is never
    dropped."""
    known: set = set(_BUILTIN_CALLABLE_NAMES)
    known |= {fn.get("name") for fn in fns if fn.get("name")}
    for ext in getattr(program, "externs", ()) or ():
        known.add(ext.name)
    for svc in getattr(program, "services", ()) or ():
        known |= set(getattr(svc, "methods", {}) or {})
    known |= set(model.sources) | set(model.sinks) | set(model.declassifiers)
    return frozenset(n for n in known if n)


def _state_bindings(body) -> frozenset:
    """The component-state world names (Slice B3): every activation-body binding
    that holds live, cross-method state — an effect-acquired world (`let store =
    effect ...`, an IR `bind`) or a mutable var. A plain immutable `let` (an
    approval, a config read) is not shared mutable state and is excluded. A `let`
    inside a provide method is method-local and is never one of these."""
    names: set = set()
    for step in body or []:
        if not isinstance(step, dict) or step.get("step") == "provide":
            continue
        bind = step.get("bind")           # an effect-acquired world (`let-effect`)
        if isinstance(bind, str):
            names.add(bind)
        name = step.get("name")           # a mutable activation var
        if isinstance(name, str) and step.get("mutable"):
            names.add(name)
    return frozenset(names)


def handoff_secret_seed(comp) -> dict:
    """A read off a Secret-declared handoff Map is confidential.

    When a component's `handoff <key>: Map[K, V]` mentions `Secret[...]` in K
    or V, its Map state starts `confidential`, as a `Secret[T]` config field
    does: what the Map holds was declared confidential whichever compilation
    wrote it. The IR records the declaration but not which binding it names,
    so every `Map.new()` acquisition of such a component is seeded. The result
    seeds `_infer_state_env`; empty for any other component."""
    if not isinstance(comp, dict):
        return {}
    handoff = comp.get("handoff")
    if not isinstance(handoff, dict):
        return {}
    head, targs = parse_type(handoff.get("type") or "")
    if head != "Map" or len(targs) != 2 or not any(map(mentions_secret, targs)):
        return {}
    seed = Taint(frozenset({CONFIDENTIAL_ORIGIN}),
                 (f"handoff {handoff.get('key')}",))
    return {s["bind"]: seed for s in comp.get("body") or ()
            if isinstance(s, dict) and s.get("step") == "let-effect"
            and isinstance(s.get("bind"), str)
            and (s.get("acquire") or {}).get("fn") == "Map.new"}


def _infer_state_env(body, model: TaintModel, source: str, line: int,
                     signatures: dict, state_names: frozenset,
                     known: frozenset, any_sink: bool,
                     secret_config: frozenset = frozenset(),
                     scope_env: dict | None = None,
                     seed: dict | None = None,
                     component: str = "") -> dict:
    """The per-component state environment (Slice B3), to a fixed point: seed each
    world from its activation binding, then join in every tainted write from every
    method (methods run in unknown order, so the join over all writers is the only
    sound seed). Non-enforcing — the refusal pass runs afterwards with this env.

    `scope_env` (issue #1983) is the persistence-resource table a state read may
    mint from, so a value read out of a store and parked in a state world keeps
    the origin the store was carrying. `seed` is a starting taint per world
    (`handoff_secret_seed`)."""
    state_env: dict = dict(seed or {})
    act_steps = [s for s in body
                 if isinstance(s, dict) and s.get("step") != "provide"]
    act = _FlowChecker(model, source, line, signatures=signatures, enforce=False,
                       known_callables=known, any_sink=any_sink,
                       state_env=state_env, state_names=state_names,
                       secret_config=secret_config, scope_env=scope_env)
    act_env: dict = {}
    act.run(act_steps, act_env)
    for name in state_names:
        seeded = act_env.get(name)
        if seeded is not None and seeded.dirty:
            real = frozenset(o for o in seeded.origins if _param_index(o) is None)
            if real:
                state_env[name] = _join(state_env.get(name, CLEAN),
                                        Taint(real, seeded.via))
    # A WRITE INTO a state world from the activation body counts too. There are
    # two ways a world becomes tainted, and the loop above sees only the first:
    #
    #   let store = effect Map.new()             # the BINDING carries the taint
    #   effect store.insert("k", config.token)   # a CALL writes INTO the world
    #
    # The second leaves nothing in `act_env["store"]` — `store` is bound to a
    # clean `Map.new()` and never rebound. `_taint_of_state_access` records it
    # where every other writer is recorded, `state_writes`, which the method
    # fixpoint below already folds in. Fold the activation body's the same way,
    # or a world written only there is seeded CLEAN and every later `.get()`
    # reads back clean — a declared `Secret[T]` losing its `confidential` origin
    # across a state write, and reaching a disclosure sink with no `endorse`
    # (§7, docs/design/256-capability-bound-secrets.md). The identical program
    # with the `insert` inside a provide method was always refused; where the
    # write is spelled is not a confidentiality boundary.
    for name, taint in act.state_writes.items():
        joined = _join(state_env.get(name, CLEAN), taint)
        if joined.dirty:
            state_env[name] = joined

    methods: list = []
    for step in body or []:
        if isinstance(step, dict) and step.get("step") == "provide":
            methods += step.get("methods") or []
    bound = 2 * len(methods) + 6
    changed = True
    while changed and bound > 0:
        changed = False
        bound -= 1
        for method in methods:
            mname = method.get("name")
            checker = _FlowChecker(
                model, source, method.get("line") or line, signatures=signatures,
                enforce=False, known_callables=known, any_sink=any_sink,
                state_env=state_env, state_names=state_names,
                secret_config=secret_config, scope_env=scope_env,
                # only names the body in a branch note; a non-enforcing walk
                # authorises and records no `endorse`
                endorse_label=(f"{component}.{mname}" if component
                               else (mname or "")))
            env: dict = {}
            _seed_param_env(model, mname, method.get("params"), env)
            _shadow_state_names(method.get("params"), state_names, env)
            checker.run(method.get("body") or [], env)
            for name, taint in checker.state_writes.items():
                old = state_env.get(name, CLEAN)
                joined = _join(old, taint)
                if joined.origins != old.origins:
                    state_env[name] = joined
                    changed = True
    return state_env


def _infer_scope_env(fns, components, model: TaintModel, filename: str,
                     signatures: dict, known: frozenset = frozenset(),
                     any_sink: bool = False, comp_config: dict | None = None,
                     scope_env: dict | None = None) -> dict:
    """The persistence-resource environment (issue #1983), to a fixed point.

    A declared persistence resource (`retention.PERSISTENCE_SINK_SCOPES`: `fs`,
    `db`, `store`, …) is shared state that outlives the body that touched it and
    whose readers declare a plain `Str`. `emission[fs] fn write(p, v)` followed by
    `emission[fs] fn read(p) -> Str` therefore round-tripped an untrusted value
    into a `Trusted[T]` sink with no refusal anywhere: the reader's declared
    return type is not evidence about the resource's contents.

    The fixpoint is the same shape as `_infer_state_env`'s and for the same
    reason: a resource has no known order of access, so the only sound seed for a
    read is the JOIN of every write to it — which makes the analysis
    order-insensitive by construction. Every body is walked NON-ENFORCINGLY (the
    refusal pass runs afterwards with the converged table) and what each crossing
    sent into each resource is joined back in, sweeping until nothing grows. The
    transfer is monotone over a finite lattice (origins are the finite
    origin-class set, the resource/name keys a finite set) and the bound is a
    safety net for a malformed graph, never the normal stop.

    Empty — and the whole feature inert, with every program byte-identical — when
    the program declares no persistence scope at all (`persistence_sinks` is
    empty)."""
    scope_env = {} if scope_env is None else scope_env
    if not model.persistence_sinks:
        return scope_env
    bodies = list(_callables(fns, components, filename))
    # a component's ACTIVATION body is a body too — the same steps
    # `_walk_component_methods` enforces over — and `_callables` only covers it
    # through a config-declaring component's synthetic `<C>#config` callable. A
    # component with no config that mints a value into a store while activating
    # is exactly as much of a writer, so it is walked here in its own right.
    for comp in components:
        if secret_config_fields(comp):
            continue  # `_callables` already yields this body as `<C>#config`
        act_steps = [s for s in (comp.get("body") or [])
                     if isinstance(s, dict) and s.get("step") != "provide"]
        if act_steps:
            cname = comp.get("name") or "?"
            bodies.append((f"{cname} activation", f"{cname}#activation", [],
                           act_steps, comp.get("source") or filename,
                           comp.get("line") or 0, frozenset(), None))
    bound = 2 * len(bodies) + 10
    changed = True
    while changed and bound > 0:
        changed = False
        bound -= 1
        for (qual, key, params, body, source, line, secret_config,
             _config_fields) in bodies:
            checker = _FlowChecker(model, source, line, signatures=signatures,
                                   enforce=False, qualname=qual,
                                   known_callables=known, any_sink=any_sink,
                                   secret_config=secret_config,
                                   comp_config=comp_config,
                                   scope_env=scope_env)
            env: dict = {}
            _seed_param_env(model, key, params, env)
            checker.run(body, env)
            for rkey, wrote in checker.scope_writes.items():
                old = scope_env.get(rkey, CLEAN)
                joined = _join(old, wrote)
                if joined.origins != old.origins:
                    scope_env[rkey] = joined
                    changed = True
    return scope_env


def _infer_signatures(fns, components, model: TaintModel, filename: str,
                      known: frozenset = frozenset(),
                      any_sink: bool = False,
                      scope_env: dict | None = None) -> dict:
    """Infer a `_Signature` for every callable, as a least fixed point over the
    same call graph the emission analysis walks (`_emitting_capabilities`).

    Each iteration re-walks every body in INFERENCE mode with the current
    signatures, seeding each parameter with a symbolic marker (plus its declared
    `Untrusted` origin, if any), and folds the findings back with `merge`. The
    transfer is monotone and the lattice is finite (parameter indices bounded by
    arity, origins by the finite origin-class set), so the iteration terminates
    at a least fixed point — mutual recursion converges exactly as G4's emission
    fixed point does. The bound guards a malformed graph from looping forever.

    `scope_env` (issue #1983) is the persistence-resource table, so a body that
    only RELOADS a resource (`fn load(p) { return emit read(p) }`) records the
    resource's origins in its own signature's `mints` — that is how the refusal
    travels across a service seam to a caller that never names the sink. The two
    lattices are mutually recursive (a signature decides which writes a caller
    records, the table decides what a read mints), so `check_taint` alternates
    the two to a joint fixed point."""
    signatures: dict[str, _Signature] = {}
    callables = list(_callables(fns, components, filename))
    comp_config = component_config_order(components)
    for _qual, key, *_rest in callables:
        signatures.setdefault(key, _Signature())

    # the fixed point converges in at most one sweep per call-graph hop; the
    # bound is a generous safety net (a malformed graph cannot loop forever),
    # never the normal stop — `changed` breaks the loop as soon as it stabilises.
    bound = 2 * len(callables) + 10
    changed = True
    while changed and bound > 0:
        changed = False
        bound -= 1
        for (qual, key, params, body, source, line, secret_config,
             config_fields) in callables:
            # A config pseudo-callable's "parameters" are read as `config.<f>`,
            # not as names, so the markers are seeded into `config_env`.
            seed_target: dict = {}
            checker = _FlowChecker(model, source, line, signatures=signatures,
                                   infer=True, qualname=qual,
                                   known_callables=known, any_sink=any_sink,
                                   secret_config=secret_config,
                                   comp_config=comp_config,
                                   scope_env=scope_env,
                                   config_env=(seed_target if config_fields
                                               else None))
            env: dict = {}
            seeded = _declared_param_origins(model, key)
            for i, pname in enumerate(params):
                origins = {_param_marker(i)} | {
                    _seed_marker(i, o) for o in seeded.get(i, ())}
                (seed_target if config_fields else env)[pname] = Taint(
                    frozenset(origins), (pname,))
            checker.run(body, env)
            returned = _resolve_seeds(checker.return_taint)
            signatures[key].note_return(returned)
            flows = {i for i in range(len(params))
                     if _param_marker(i) in returned.origins}
            mints = {o for o in returned.origins
                     if _param_index(o) is None}
            # the parameters that reach the return as an `endorse` result, with
            # the origins cleared on the way: read off the RETURN taint, so an
            # endorse whose result is dropped contributes nothing
            endorsed: dict = {}
            for o in returned.origins:
                parts = _endorsed_parts(o)
                if parts is not None:
                    endorsed.setdefault(parts[0], set()).add(parts[1])
            if signatures[key].merge(flows, mints, checker.sink_hits,
                                     endorsed,
                                     checker.persistence_hits,
                                     checker.model_hits,
                                     checker.declassify_hits):
                changed = True
    return signatures


def _lattice_size(signatures: dict, scope_env: dict) -> int:
    """The combined monotone measure of the two mutually-recursive lattices
    (issue #1983): the signature table and the persistence-resource table. Every
    real growth of either strictly increases it (`_Signature.merge` and
    `_infer_scope_env` both only ever add), so an alternating sweep that leaves
    it unchanged has reached their JOINT fixed point."""
    total = 0
    for sig in signatures.values():
        total += (len(sig.flows_to_return) + len(sig.mints)
                  + len(sig.reaches_sink) + len(sig.persists_at)
                  + len(sig.models_at) + len(sig.declassifies_at))
        total += sum(len(v) for v in sig.endorsed.values())
    for taint in scope_env.values():
        total += len(taint.origins)
    return total


def check_taint(program, fns, components, model: TaintModel,
                filename: str, untrusted: bool = False,
                tests: list | None = None) -> None:
    """Refuse any untrusted value that reaches a sink without a declassifier
    (G9). No-op — and byte-identical — when the program uses no qualifier and
    declares no `route` (a routed operation's parameters are request values, so
    a routed program is never vacuous; item 457).

    `untrusted` (item 274) marks the untrusted-author profile: a G9 sink
    refusal then carries the collapsed navigable verdict instead of teaching a
    declassifier the profile's `no_declassify` would itself refuse.

    Slice B: taint propagates across call boundaries. First infer a per-callable
    taint signature to a least fixed point, then make one refusal pass in which
    every call site applies the callee's signature — a tainted argument reaching
    a `reaches_sink` position is refused at the *call site*, with a via chain
    that crosses component boundaries."""
    if not model.active:
        return

    known = _known_callables(program, fns, components, model)
    any_sink = bool(model.sinks)
    signatures = _infer_signatures(fns, components, model, filename, known, any_sink)
    comp_config = component_config_order(components)
    # issue #1983: the persistence-resource table, before the refusal pass, so a
    # read of a resource mints what was written into it. Computed from the
    # program's declared persistence scopes, and empty (the whole feature inert)
    # when it declares none.
    scope_env = _infer_scope_env(fns, components, model, filename, signatures,
                                 known, any_sink, comp_config)
    if scope_env:
        # The two lattices are mutually recursive: a signature decides which
        # writes a caller records and where the refusal travels, while the
        # resource table decides what a read mints. Alternate to their JOINT
        # fixed point — a wrapper that only reloads a resource
        # (`fn load(p) { return emit read(p) }`) only carries the origin into its
        # own signature once the table says the resource is dirty, and its
        # caller is judged on that signature.
        bound = 2 * (len(scope_env) + len(signatures)) + 10
        measure = _lattice_size(signatures, scope_env)
        while bound > 0:
            bound -= 1
            signatures = _infer_signatures(fns, components, model, filename,
                                           known, any_sink, scope_env)
            scope_env = _infer_scope_env(fns, components, model, filename,
                                         signatures, known, any_sink,
                                         comp_config, scope_env)
            grown = _lattice_size(signatures, scope_env)
            if grown == measure:
                break
            measure = grown

    # top-level pure fns (lowered IR): seed params declared `Untrusted[T]`, run
    # the refusal pass, AND collect each fn's declassification/reach provenance
    # (item 249, Finding 2). A top-level `fn` declassifier — `endorse[web] fn
    # wash(...)` — is not owned by a component, so without this its downgrade is
    # invisible to the `declassify:` audit token, `may not declassify` policy, and
    # `audit --diff`. Every component that (transitively) reaches the washer folds
    # its provenance onto its own boundary entry, exactly as a provide method's is.
    fn_prov: dict[str, tuple[set, list, set]] = {}
    for fn in fns:
        checker = _FlowChecker(model, fn.get("source") or filename,
                               fn.get("line") or 0, signatures=signatures,
                               endorse_allowed=model.declared_endorse.get(
                                   fn["name"], frozenset()),
                               endorse_label=fn["name"],
                               known_callables=known, any_sink=any_sink,
                               untrusted=untrusted, scope_env=scope_env)
        env: dict = {}
        _seed_param_env(model, fn["name"], fn.get("params"), env)
        checker.run(fn.get("body") or [], env)
        if checker.declassified or checker.reaches:
            fn_prov[fn["name"]] = (set(checker.declassified),
                                   list(checker.declassify_records),
                                   set(checker.reaches))

    # issue #3471: a plain `test` body is the same callable scope a `fn` body
    # is, so the flow verdict applies there too - a `Secret[T]` (or untrusted)
    # value reaching a sink inside a `test` is refused exactly as in a `fn`.
    # Lifecycle tests are excluded: their bodies are activation steps, not a
    # pure expression scope.
    if tests:
        test_decls = {d.name: (program.decl_files.get(id(d), filename), d.line)
                      for d in getattr(program, "tests", ()) or ()}
        for t in tests:
            if t.get("lifecycle"):
                continue
            tname = t.get("name") or ""
            tfile, tline = test_decls.get(tname, (filename, 0))
            tchecker = _FlowChecker(model, tfile, tline, signatures=signatures,
                                    endorse_allowed=model.declared_endorse.get(
                                        tname, frozenset()),
                                    endorse_label=tname,
                                    known_callables=known, any_sink=any_sink,
                                    untrusted=untrusted, scope_env=scope_env)
            tchecker.run(t.get("body") or [], {})

    # the fn -> fn call graph, walked only when a top-level fn actually declassifies
    # (empty otherwise, so an endorse-free program stays byte-identical). Lets a
    # component fold the provenance of every washer it reaches, directly or through
    # another fn.
    fn_names = {fn.get("name") for fn in fns}
    fn_calls: dict[str, set] = {}
    if fn_prov:
        from .emission_analysis import _calls_in  # noqa: PLC0415 — lazy, avoids cycle
        for fn in fns:
            called: set = set()
            _calls_in(fn.get("body") or [], called)
            fn_calls[fn["name"]] = {c for c in called if c in fn_names}

    def _reached_fns(body) -> set:
        """Top-level fn names a component body reaches, transitively."""
        direct: set = set()
        _calls_in(body, direct)
        seen: set = set()
        stack = [c for c in direct if c in fn_names]
        while stack:
            name = stack.pop()
            if name in seen:
                continue
            seen.add(name)
            stack.extend(fn_calls.get(name, ()))
        return seen

    # the IR carries no per-body line, so fall back to the component's declared
    # line (from the AST) — better than 0 for a component-body refusal.
    comp_lines = {c.name: getattr(c, "line", 0)
                  for c in getattr(program, "components", ())}

    # component provide-method bodies (lowered IR)
    for comp in components:
        source = comp.get("source") or filename
        comp_body = comp.get("body") or []
        line = comp_lines.get(comp.get("name"), 0)
        # Slice B3: thread taint through component state — compute each world's
        # accumulated taint to a fixed point before the refusal pass, so a value
        # stored by one method is seen tainted when another reads it.
        state_names = _state_bindings(comp_body)
        secret_config = secret_config_fields(comp)
        state_env = (_infer_state_env(comp_body, model, source, line, signatures,
                                      state_names, known, any_sink,
                                      secret_config, scope_env=scope_env,
                                      seed=handoff_secret_seed(comp),
                                      component=comp.get("name") or "")
                     if state_names else {})
        reaches, declassified, records, approvals = _walk_component_methods(
            comp_body, model, source, line, signatures,
            comp.get("name") or "", known, any_sink, state_env, state_names,
            untrusted=untrusted, secret_config=secret_config,
            comp_config=comp_config, scope_env=scope_env)
        # item 249, Finding 2: fold the provenance of every top-level fn washer
        # this component reaches onto its own surface, so a declassification done
        # inside a helper fn is not invisible to the audit token / policy.
        if fn_prov:
            for name in _reached_fns(comp_body):
                fp = fn_prov.get(name)
                if fp is None:
                    continue
                declassified |= fp[0]
                records.extend(fp[1])
                reaches |= fp[2]
        # fold the per-component provenance onto the IR entry (Decision 5), so
        # `_boundary` can emit `taint:`/`declassify:` tokens. Additive: absent
        # when the component touches no taint, so its IR stays byte-identical.
        if reaches or declassified:
            comp["taint"] = {
                "reaches": sorted(reaches),
                "declassify": sorted(declassified),
                # Slice D (D2): approval scopes threaded on tainted sends, so the
                # `<origin>-taint may not reach <cap> without approval` tier can
                # tell an approved flow from a bare one. Present only when a
                # tainted send is approval-covered, so it never moves a plain surface.
                **({"reach_approvals": sorted(approvals)} if approvals else {}),
                # Slice C: the enriched declassify records ride beside the coarse
                # `declassify:<origin>` token (which stays the stable diff key).
                # Sorted for a deterministic audit surface.
                **({"declassify_records": sorted(
                    records, key=lambda r: (str(r.get("origin")),
                                            str(r.get("method")),
                                            r.get("line") or 0))}
                   if records else {}),
            }


# ---------------------------------------------------------------------------
# item 444: the compile-to-runtime taint-origin channel
# ---------------------------------------------------------------------------


def _secret_param(params) -> bool:
    """Whether any declared parameter carries the `Secret[T]` IR marking."""
    if not isinstance(params, (list, tuple)):
        return False
    return any(isinstance(p, dict) and p.get("secret") for p in params)


def declares_confidential_surface(ir) -> bool:
    """Whether a composition declares ANY surface that can mint the `secret` or
    `confidential` origin, read off the IR document alone (item 444).

    These declarations are the only places the two origins enter the value
    graph. `extract_and_normalize` mints `secret` from a bound emission
    capability (`secret_caps`, item 256 Slice 1 — the `secrets` IR key) and
    `confidential` from a `Secret[T]` extern return (`secret_return`), a
    `Secret[T]` parameter on an extern / service operation / top-level fn
    (`params[i]["secret"]`) and a `Secret[T]` config field (`config[i]["secret"]`)
    — and from nothing else. A composition that declares none of them therefore
    cannot produce a value carrying either origin, anywhere, at any crossing.

    Every marking read here is one the compiler already stamps for the runtime's
    own redaction (`backends/python/confidential.SecretIndex` reads the same
    keys), so this adds no IR surface of its own."""
    if not isinstance(ir, dict):
        return True                                  # no IR is no proof
    if ir.get("secrets"):
        return True
    for spec in (ir.get("services") or {}).values():
        for method in ((spec or {}).get("methods") or {}).values():
            if _secret_param((method or {}).get("params")):
                return True
    for ext in (ir.get("externs") or ()):
        if not isinstance(ext, dict):
            continue
        if ext.get("secret_return") or ext.get("secrets"):
            return True
        if _secret_param(ext.get("params")):
            return True
    for fn in (ir.get("functions") or ()):
        if isinstance(fn, dict) and _secret_param(fn.get("params")):
            return True
    for comp in (ir.get("components") or ()):
        if not isinstance(comp, dict):
            continue
        for cfield in (comp.get("config") or ()):
            if isinstance(cfield, dict) and cfield.get("secret"):
                return True
    return False


class OriginIndex:
    """What the taint checker proved about a composition, read back off the IR
    document the driver already holds (roadmap item 444).

    Item 121's `promptDigest` is a fail-closed gate: `revl_prompt_digest`
    (`backends/python/runtime.py`) emits a digest ONLY when taint analysis is
    engaged AND the crossing's arguments are proven to carry neither `secret`
    (the bound provider key, item 256 Slice 1) nor `confidential` (the
    `Secret[T]` qualifier, Slice 3). Until this landed the driver had no channel
    to answer either question and passed `taint_engaged=False` unconditionally,
    so the digest was suppressed on every shipped run — safe, and inert.

    The channel is the IR itself, so no new IR key exists and every golden
    document stays byte-identical. Two facts are read off it:

    * :attr:`engaged` — the whole-program CERTIFICATE
      (:func:`declares_confidential_surface`, inverted). True only when the
      composition declares no surface that can mint `secret` or `confidential`
      anywhere. That it is a DECLARATION-level proof is exactly what makes it
      sound: it is deliberately NOT a per-crossing judgment, because in the
      refusal pass an unqualified parameter is seeded CLEAN, so a per-crossing
      origin set is an UNDER-approximation across a call boundary — and a
      fail-closed gate must never rest on one.

    * :meth:`origins_for` — the origins the checker's flow walk recorded as
      REACHING an emission crossing in that component (`comp["taint"]["reaches"]`,
      item 249 Decision 5): the union over that component's crossings, so it
      OVER-approximates any single one. It can therefore only over-suppress,
      never under-suppress — the same direction as `SecretIndex.crossing`'s
      operation-name fallback.

    Both must hold for a digest to be emitted. The certificate is what turns
    `taint_engaged` on; the origins are then re-checked by `revl_prompt_digest`
    itself, so a future checker change that let `confidential` reach a crossing
    under a clean certificate is still caught by the gate it already has. A
    composition that declares ANY confidentiality surface certifies FALSE and
    every one of its crossings stays suppressed."""

    __slots__ = ("_certified", "_reaches")

    def __init__(self, ir=None) -> None:
        # A document with no `components` key is not a composition this can
        # reason about (a bare or partial driver, a generation not yet
        # compiled): unproven, so the gate stays closed.
        usable = isinstance(ir, dict) and "components" in ir
        self._certified = bool(usable) and not declares_confidential_surface(ir)
        self._reaches: dict = {}
        if not usable:
            return
        for comp in (ir.get("components") or ()):
            if not isinstance(comp, dict):
                continue
            comp_taint = comp.get("taint")
            if isinstance(comp_taint, dict):
                self._reaches[comp.get("name")] = frozenset(
                    comp_taint.get("reaches") or ())

    @property
    def engaged(self) -> bool:
        """Whether the taint analysis counts as ENGAGED for the digest gate: the
        composition is certified to declare no `secret`/`confidential` surface,
        so what the flow walk recorded at a crossing is a complete account of
        the origins that crossing's arguments can carry."""
        return self._certified

    def origins_for(self, component) -> frozenset | None:
        """The origins the checker recorded reaching an emission crossing in
        `component`, or ``None`` when the composition is not certified (which
        `revl_prompt_digest` treats as unproven and suppresses). A certified
        component the walk recorded nothing for carries no origin at all."""
        if not self._certified:
            return None
        return self._reaches.get(component, frozenset())


def splice_declassifiers(node):
    """Replace every `endorse(v)` call node with its argument `v`, everywhere in
    the IR. `endorse` is identity on the base type (its whole job is the taint
    downgrade, which the verdict has already consumed), so after `check_taint`
    runs it is spliced out and no emitter or golden ever sees a call to it.

    Runs over the whole document, so a program with no `endorse` is rebuilt
    identically (byte-identity). Returns the transformed node."""
    if isinstance(node, list):
        return [splice_declassifiers(item) for item in node]
    if not isinstance(node, dict):
        return node
    name = None
    if node.get("kind") == "fn":
        name = node.get("name")
    elif node.get("kind") == "call":
        callee = node.get("callee")
        if isinstance(callee, dict) and callee.get("kind") == "var":
            name = callee.get("name")
    if name == "endorse":
        args = node.get("args") or []
        if args:
            return splice_declassifiers(args[0])
    return {key: splice_declassifiers(value) for key, value in node.items()}


def _walk_component_methods(body, model: TaintModel, source: str,
                            line: int = 0,
                            signatures: dict | None = None,
                            component: str = "",
                            known: frozenset = frozenset(),
                            any_sink: bool = False,
                            state_env: dict | None = None,
                            state_names: frozenset = frozenset(),
                            untrusted: bool = False,
                            secret_config: frozenset = frozenset(),
                            comp_config: dict | None = None,
                            scope_env: dict | None = None
                            ) -> tuple[set, set, list, set]:
    reaches: set = set()
    declassified: set = set()
    records: list[dict] = []
    approvals: set = set()

    # The ACTIVATION body (every step that is not a `provide` block). It runs once
    # when the component activates and is exactly where `examples/migrator.rvl` and
    # `examples/fault_sweep_two_phase.rvl` teach authors to write emissions — so an
    # `emit` here is a real boundary crossing and must face the same refusals a
    # `provide` method's does. Nothing enforced over it before: the only other walk
    # of these steps is `_infer_state_env`'s deliberately NON-enforcing seeding
    # sweep, which runs BEFORE the state fixed point has converged (refusing there
    # would depend on iteration order, and it is skipped entirely when the component
    # has no state world). That sweep stays non-enforcing; this is the one enforcing
    # pass, run after `state_env` is final, so each activation-body statement is
    # walked by exactly one enforcing checker and no diagnostic is reported twice.
    act_steps = [s for s in body
                 if isinstance(s, dict) and s.get("step") != "provide"]
    if act_steps:
        act = _FlowChecker(
            model, source, line, signatures=signatures,
            # a component activation body carries no `endorse[...]` slot of its
            # own (only a `fn` or a service operation can declare one), so an
            # `endorse` written here is undeclared and refused — a declassification
            # is never ambient (Slice C).
            endorse_allowed=frozenset(),
            endorse_label=f"{component} activation" if component else "activation",
            known_callables=known, any_sink=any_sink,
            state_env=state_env if state_env is not None else {},
            state_names=state_names, untrusted=untrusted,
            # an activation-body `return` is not a crossing of the service / MCP
            # bridge, so the provide-method return rules do not apply here.
            provide_return=False, secret_config=secret_config,
            comp_config=comp_config, scope_env=scope_env,
            # issues #3122/#3128: the activation body reaches the same required
            # services, so its value-form emissions resolve their declarations.
            requires_map=model.component_requires.get(component, {}))
        act.run(act_steps, {})
        reaches |= act.reaches
        declassified |= act.declassified
        records.extend(act.declassify_records)
        approvals |= act.reach_approvals

    for step in body:
        if not isinstance(step, dict):
            continue
        if step.get("step") == "provide":
            for method in step.get("methods") or []:
                mname = method.get("name")
                label = f"{component}.{mname}" if component else (mname or "")
                checker = _FlowChecker(
                    model, source, method.get("line") or line,
                    signatures=signatures,
                    endorse_allowed=model.declared_endorse.get(mname, frozenset()),
                    endorse_label=label, known_callables=known, any_sink=any_sink,
                    state_env=state_env if state_env is not None else {},
                    state_names=state_names, untrusted=untrusted,
                    provide_return=True, secret_config=secret_config,
                    comp_config=comp_config, scope_env=scope_env,
                    # issues #3122/#3128: same resolution as the activation body.
                    requires_map=model.component_requires.get(component, {}),
                    # item 514: the action this body IS, so a model crossing it
                    # reaches is judged against the `route model` block keyed to
                    # this name.
                    component=component, action=mname or "")
                env: dict = {}
                _seed_param_env(model, mname, method.get("params"), env)
                _shadow_state_names(method.get("params"), state_names, env)
                checker.run(method.get("body") or [], env)
                reaches |= checker.reaches
                declassified |= checker.declassified
                records.extend(checker.declassify_records)
                approvals |= checker.reach_approvals
    return reaches, declassified, records, approvals

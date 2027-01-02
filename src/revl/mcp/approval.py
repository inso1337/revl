"""The auto-approve-unless-irreversible policy core (roadmap item 246, Slice 1).

The policy has no vocabulary for naming actions. Its only input is the CHECKED
effect class of a call, and its output is one of three postures: proceed
silently (class a, witnessed-revertible), proceed and enumerate at commit
(class b, deferred emission), or stop for a human (class c, an immediate
emission with no checked inverse). Derivation is the whole product — the moment
the policy could say "rm is fine" it would be an allowlist with extra steps
(docs/design/246-auto-approve.md, "The one thing to get right").

This module builds the per-generation **class map** the decision reads. The map
is derived from the CHECKED effect facts — the `query.Composition` per-scope
facts and the `_emitting_capabilities` fixed point over them, the same surface
`_crossings` aggregates and `revl audit` prints — never the advisory
`schema._method_effects` walk, which misses the `*` first-class-value widening a
callback-smuggled emission needs (Decision 2, Fix 10). Two things the review
sharpened live here:

  * **the map classifies ACTIVATION reach as well as provided operations**
    (Fix 1): an emission moved into a component's activation body must not dodge
    the per-call prompt, so `load`/`swap` answer for their own crossings;
  * **a call's class is the worst class over its whole reach CLOSURE** (Fix 3):
    the target's provider plus every provider it transitively reaches across the
    service seam, so a swap of a transitively-reached provider invalidates a
    standing approval for an untouched caller.

The ticket two-step reuses 245's hash-bound consent shape: the candidate hash is
over the reach-closure semantic entries, and the outstanding-ticket table
(keyed by the ticket hash) refuses a hash the server never issued.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json

from .. import cap_order
from ..policy import TAINT_FOLD_ORIGINS, component_realms
from ..query import Composition, SHARED_REALM, _channels, _walk
from ..taint import REDACTED_SECRET

# the target classes a service emission may take over (issue #1707): a target
# whose reach is made of checked witnessed or deferred crossings.
_RELAYABLE = frozenset({"a", "b"})

# worst-class ordering: (c) > (b) > (a) > none. One prompt covers the whole call
# or none of it — the same all-or-nothing rule admission and the operator gate
# already use (Decision 1).
_ORDER = {None: 0, "a": 1, "b": 2, "c": 3}


def _cap_covers(wide: str, narrow: str) -> bool:
    """Whether the declared capability spelling `wide` COVERS `narrow` in the
    item-294 partial order (narrow at or below wide). The single point where the
    class map speaks the order; fails closed and additive (an identical spelling
    or an unparseable one reduces to string equality, so a parameter-free class
    map is bit-for-bit unchanged)."""
    if wide == narrow:
        return True
    try:
        return cap_order.covers(cap_order.parse_stored_cap(wide),
                                cap_order.parse_stored_cap(narrow))
    except cap_order.CapError:
        return False


def worse(x: str | None, y: str | None) -> str | None:
    """The worse (more-irreversible) of two action classes."""
    return x if _ORDER[x] >= _ORDER[y] else y


def _semantic(entry: dict) -> dict:
    """A component IR entry without provenance — the semantic content a swap
    actually touches (the same equality `operator._semantic` and
    `operator._changed_targets` use). Two compiles of the same component compare
    equal, so the reach-closure hash is stable across an edit elsewhere."""
    return {k: v for k, v in entry.items() if k != "source"}


def _rebound_names(nodes) -> set:
    """Every name a lowered scope BINDS after entry: `let`/`assign` targets and
    `for`/`effect` binders. A method parameter that appears here no longer names
    the caller's argument at the extern call site, so the resource-scope dataflow
    refuses to bind it (item 427 F2)."""
    names: set = set()
    for node in _walk(nodes):
        if not isinstance(node, dict):
            continue
        step = node.get("step")
        if step in ("let", "assign") and isinstance(node.get("name"), str):
            names.add(node["name"])
        elif step in ("for", "effect") and isinstance(node.get("bind"), str):
            names.add(node["bind"])
    return names


def _call_arg_lists(nodes, callee: str) -> list:
    """Every positional argument list at a DIRECT call to `callee` inside
    `nodes`. Both lowered encodings: the component `{kind: fn, name}` form and
    the pure `{kind: call, callee: {kind: var, name}}` form."""
    out: list = []
    for node in _walk(nodes):
        if not isinstance(node, dict):
            continue
        if node.get("kind") == "fn" and node.get("name") == callee:
            out.append(list(node.get("args") or []))
        elif node.get("kind") == "call":
            target = node.get("callee")
            if isinstance(target, dict) and target.get("kind") == "var" \
                    and target.get("name") == callee:
                out.append(list(node.get("args") or []))
    return out


def _canon(obj) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"))


def _sha(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


class UnencodableTicketArgs(TypeError):
    """A call argument with no canonical encoding, so no digest can name it."""


# the key types `json.dumps` writes itself; any other key raises before the
# `default` hook is consulted, so it is refused by `_check_canonical` instead
_JSON_KEYS = (str, int, float, bool, type(None))


def _is_case_class(cls) -> bool:
    """Is `cls` an emitted ADT / `Result` case class? The class-level reading
    `backends/python/bridge.py` `_is_case_class` uses to admit a wire `$kind`:
    every class in the MRO but `object` declares its OWN `__slots__` (the ADT
    base `()`, a nullary case `()`, a payload case `("value",)`), and the slots
    are at most `value`. The instance-level `_is_emitted_case` would also admit
    a builtin with no `__dict__` (`bytes`, `set`, `datetime`, `Decimal`) and
    encode it as a constant `{"$kind": "bytes"}` that ignores the value, so two
    different values would digest equal; the class-level reading refuses them,
    since a builtin declares no `__slots__` of its own."""
    if not isinstance(cls, type) or cls is object \
            or getattr(cls, "__module__", None) == "builtins" \
            or dataclasses.is_dataclass(cls):
        return False
    slots: set[str] = set()
    for klass in cls.__mro__:
        if klass is object:
            continue
        declared = klass.__dict__.get("__slots__")
        if declared is None:
            return False
        slots.update((declared,) if isinstance(declared, str) else declared)
    return slots <= {"value"}


def _refuse(what: str, why: str) -> UnencodableTicketArgs:
    return UnencodableTicketArgs(
        f"cannot digest {what}: {why}. Only scalars, lists, records, Opt and "
        f"emitted cases have a canonical encoding; an opaque host value or live "
        f"handle has none, and a `str`/`repr` spelling could make two different "
        f"values digest equal")


def _check_canonical(value) -> None:
    """Refuse, by name, any value in an argument list that has no faithful
    canonical encoding. It only raises: the digest text of a list it admits is
    written by `_canonical_arg`."""
    if value is None or isinstance(value, (bool, int, float, str, bytes)):
        return
    if isinstance(value, (list, tuple)):
        for item in value:
            _check_canonical(item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, _JSON_KEYS):
                raise _refuse(f"a {type(key).__name__!r} map key",
                              "a key is written as JSON text and has no "
                              "canonical form for a non-scalar")
            _check_canonical(item)
        return
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        for field in dataclasses.fields(value):
            _check_canonical(getattr(value, field.name))
        return
    if not _is_case_class(type(value)):
        raise _refuse(f"a {type(value).__name__!r} argument",
                      "it is not a scalar, list, record, Opt or emitted case")
    if hasattr(value, "value"):
        _check_canonical(value.value)


# the digest's own tag character: `$kind` / `$value` name an emitted case and
# `$bytes` a `Bytes`. A map key that starts with it is written with one more.
_DIGEST_TAG = "$"


def _digest_key(key):
    """A map key as the digest writes it. A `Map[Str, V]` key is an arbitrary
    string, so a key that starts with `$` is written with the `$` doubled
    (`$kind` as `$$kind`, `$$x` as `$$$x`); every other key is written as it
    is. A tagged form's keys start with exactly one `$`, so no map is written
    as a tagged form, and doubling is one to one, so two maps with different
    keys are still written apart. Digest only: the wire encoding
    (`http_face._encode_value`, the bridge's twin) does not escape."""
    if isinstance(key, str) and key.startswith(_DIGEST_TAG):
        return _DIGEST_TAG + key
    return key


def _canonical_arg(value):
    """The JSON value `_args_digest` writes for `value`, which
    `_check_canonical` has admitted. It is the canonical wire encoding (the
    HTTP face's `_encode_value`, the bridge's twin) with three additions, so
    that two different argument lists are never written the same way:

    - a routed face's NATIVE variant case (`Method.Get`, `Empty`) is written
      as the wire's `{"$kind": ...}` / `{"$kind": ..., "$value": ...}` (issue
      #3005);
    - a revl `Bytes` (python `bytes`; a routed `Request.body` is one, issue
      #3540) has no wire form on that encoding and is written as
      `{"$bytes": <base64>}`;
    - a map key that starts with `$` is written with the `$` doubled
      (`_digest_key`, issue #4021). No record can spell a tagged form (a
      field name never starts with `$`), but a `Map[Str, V]` key can: without
      the doubling the map `{"$kind": "Get"}` was written exactly as the case
      `Get`, and the map `{"$bytes": "YWFh"}` exactly as `b"aaa"`.

    A python dict is always written as a map. That includes a dict that
    spells a case the way the wire does: handed to the digest as an argument
    it is a map with a `$kind` key, and it is written apart from the native
    case. An argument list with no map key starting with `$` is written byte
    for byte as a bare `json.dumps` writes it."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_canonical_arg(item) for item in value]
    if isinstance(value, dict):
        return {_digest_key(key): _canonical_arg(item)
                for key, item in value.items()}
    if isinstance(value, bytes):
        return {"$bytes": base64.b64encode(value).decode("ascii")}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {f.name: _canonical_arg(getattr(value, f.name))
                for f in dataclasses.fields(value)}
    if _is_case_class(type(value)):
        tagged = {"$kind": type(value).__name__}
        if hasattr(value, "value"):
            tagged["$value"] = _canonical_arg(value.value)
        return tagged
    raise _refuse(f"a {type(value).__name__!r} argument",
                  "it is not a scalar, list, record, Opt or emitted case")


def _args_digest(args) -> str:
    listed = list(args or [])
    _check_canonical(listed)
    text = json.dumps(_canonical_arg(listed), sort_keys=True,
                      separators=(",", ":"))
    return _sha(text)


class ApprovalRequired(Exception):
    """A class-(c) crossing that no standing approval covers. Carries the ticket
    the two-step relays to the human. Raised from the single chokepoint
    (`Session.call`) and from the activation gate (`load`/`swap`) so every
    internal re-invocation — `replay_forward` included — passes through it."""

    def __init__(self, ticket: dict) -> None:
        super().__init__("approval required for a class-(c) crossing")
        self.ticket = ticket
        # The composition a `load` or `swap` was booting when this was raised,
        # set by `Session` on the way out. `None` for a call on the running
        # composition. The server reads it so a swap's ticket names the host
        # code of the composition the yes admits, not of the one it replaces.
        self.candidate: dict | None = None


def two_step_payload(ticket: dict, *, how_to_approve: str) -> dict:
    """Shape an `ApprovalRequired` into the ticket two-step RESULT (item 246).

    Lives here, beside the exception, because more than one MCP surface can
    raise it and the two have already drifted apart once: the compiler server
    renders the ticket, while the composed server (`composed.py`) caught it in a
    broad `except Exception` and returned an opaque `"ApprovalRequired: ..."`
    runtime diagnostic with no ticket and no hash (roadmap 425 F4's shape, on
    its second surface). Both fail CLOSED — the crossing does not fire either
    way — but a caller that never receives a hash can never get the crossing
    APPROVED, so the refusal is a dead end instead of a step.

    `how_to_approve` is the surface's own answer to "what can I do instead"
    (item 274): the two servers mint a yes through different channels.
    """
    return {
        "ok": False,
        "approvalRequired": True,
        "note": ("a class-(c) crossing (an irreversible emission with no checked "
                 "inverse) needs a human yes — nothing fired. " + how_to_approve),
        "ticket": ticket,
    }


# What a yes ALSO does when the crossing's resource target came from a caller
# argument (roadmap 425 F3 / 427 F5). The asymmetry this states is otherwise
# invisible: a call's arguments are only ever HASHED into the ticket
# (`argsDigest`), except for a parameter whose NAME is a resource kind — one in
# `cap_order._REGISTRY` (`path`, `host`, `table`), or one a capability DECLARES
# for itself (issue #1938, `capability mail.send(account: discrete)`) — whose
# runtime VALUE is lifted out and bound into the capability spelling — which
# `record_approval_granted` then writes verbatim to a durable, cross-session,
# plaintext log. Nothing told the author that naming a parameter `path` changes
# where its values end up, and
# nothing told the operator that a yes persists this one. Same move item 425 F1
# made with `unreviewedHostCode`: the ticket must not understate what a yes means.
#
# The sentence is written per MODE, because a disclosure that describes the other
# session's behaviour is worse than none: under the default the value does NOT
# reach the log, and telling an operator it does would train them to ignore the
# field. `_CALLER_VALUE_PROVENANCE` is the half both modes share.
_CALLER_VALUE_PROVENANCE = (
    "this crossing's resource target is a value the CALLER passed in, not a "
    "literal the author wrote. It is the one argument of this call that is not "
    "merely hashed into `argsDigest`: because the parameter is named for a "
    "resource kind (`path`/`host`/`table`, or a dimension the capability "
    "declares for itself — issue #1938), its runtime value is lifted out and "
    "bound into the capability spelling you are approving. ")
_CALLER_VALUE_DURABILITY_BOUND = _CALLER_VALUE_PROVENANCE + (
    "This session runs `--approval-record-values bound`, so approving ALSO "
    "writes that value verbatim into the durable approval log "
    "(`record_approval_granted` -> the cross-session WAL, plaintext at rest). To "
    "keep a sensitive value out of it, declare the parameter `Secret[Str]` — it "
    "then binds to the redacted placeholder everywhere (item 416c), at the cost "
    "of the resource fold, since every secret-valued crossing binds to the SAME "
    "placeholder and a standing grant scoped to it is refused. An operator can "
    "withhold caller values from the log for the whole session instead with "
    "`revl mcp serve --approval-record-values withheld` (the default).")
_CALLER_VALUE_DURABILITY_WITHHELD = _CALLER_VALUE_PROVENANCE + (
    "This session runs `--approval-record-values withheld` (the default), so the "
    "value stays in this ticket and does NOT reach the durable cross-session "
    "approval log — it is recorded there as UNRECORDED. The cost is that this "
    "approval cannot fold into a distilled `auto-approve` rule naming the target, "
    "so a repeated crossing keeps prompting; `revl mcp serve "
    "--approval-record-values bound` records it verbatim and restores that fold.")
_MODE_DURABILITY = {
    "bound": _CALLER_VALUE_DURABILITY_BOUND,
    "withheld": _CALLER_VALUE_DURABILITY_WITHHELD,
}


class ClassMap:
    """The per-generation call classifier (Decision 2). Built at load/swap over
    EVERY scope of every component — each provide-method AND each activation
    body — from the checked reach facts. The per-call decision is then a
    dictionary lookup; nothing is compiled or re-derived on the hot path."""

    def __init__(self, ir: dict, index: Composition | None = None) -> None:
        """`index` is an already-built `query.Composition` over the SAME `ir`,
        for a caller that holds one (`erase_report._crossings`)."""
        self.ir = ir
        self.index = index if index is not None else Composition(ir)
        self._cardinality: dict | None = None   # issue #1755, built on demand
        self._cardinality_error: str | None = None
        self._semantic = {c["name"]: _semantic(c)
                          for c in ir.get("components") or []}
        # direct (non-transitive) classification per scope, with every
        # relayable service emission given its target's class (issue #1707)
        self._direct: dict[str, dict] = self._classify_relaxed()
        # class-(c) capability -> the scopes that raise it DIRECTLY. The
        # resource-scope dataflow (item 427 F2) may only bind a token whose sole
        # origin inside the reach closure is the scope the caller's args land in.
        self._classc_scopes: dict[str, set] = {}
        for sid, direct in self._direct.items():
            for cap in direct["classC"]:
                self._classc_scopes.setdefault(cap, set()).add(sid)
        # component -> (externs, pure fns) its scopes reach. The candidate hash
        # closes over these (item 427 F4): the `@py` host bodies ARE the crossing,
        # so a swap that rewrites only a body must invalidate the standing token.
        self._reached_host: dict[str, tuple] = {}
        for name in self.index.components:
            self._reached_host[name] = self._reached_host_code(name)
        # the reach-closure fold: worst class over the scope AND every scope it
        # reaches across the service seam (Decision 1's worst-class-over-reach).
        self._reach: dict[str, dict] = self._fold_all(self._direct)

    # -- item 296 §6.3: alias token carry-over, at the fold ------------------

    def _carried_caps(self, component: str, key: str, method: str) -> set[str]:
        """The capability tokens an `emit key.method(...)` service crossing
        contributes, resolving an aliased require's `carrying(...)` binding to
        the consumer-facing tokens it stands in for (item 296 §6.3). Ordinarily
        (no carry) the sole token is the require KEY itself, byte-identical to
        the pre-296 fold.

        This mirrors `emission_analysis.crossing_caps`, the SAME resolution the
        checker's G4 attribution uses, including its launder-safety: the carry
        is honored only when it faithfully covers the candidate method's DECLARED
        reach. A bare/unbounded candidate emission, or one reaching more distinct
        boundaries than the carry names, also contributes `*` — the unnameable
        boundary — so this fold can never read a wider candidate emission as the
        narrower carried set. The two folds thus agree on the adapted call's real
        boundary, which is the whole point of §6.3."""
        comp = self.index.components.get(component) or {}
        carried = (comp.get("carry") or {}).get(key)
        if not carried:
            return {key}
        result = set(carried)
        service = (comp.get("requires") or {}).get(key)
        decl = (((self.index.services.get(service) or {}).get("methods") or {})
                .get(method))
        cand_caps = decl.get("capabilities") if decl is not None else None
        if decl is None or cand_caps is None:
            # unknown, or a bare/unbounded candidate emission: a finite carry
            # cannot bound it — surface the unnameable boundary.
            result.add("*")
        elif len(set(cand_caps)) > len(set(carried)):
            # the carry names fewer boundaries than the candidate declares: at
            # least one real boundary would vanish through the alias.
            result.add("*")
        return result

    # -- per-scope direct classification -----------------------------------

    def _classify_direct(self, scope: dict, relayed: dict | None = None) -> dict:
        """One scope's own crossings and class. `relayed` maps `(key, method)`
        to the class a relayable service emission in THIS scope takes from its
        target (`_classify_relaxed`); every other service emission is (c)."""
        relayed = relayed or {}
        facts = scope["facts"]
        cls: str | None = None
        crossings: list[dict] = []
        caps: set[str] = set()
        # the CLASS-(c) subset of `caps`: the capabilities this scope reaches via
        # a class-(c) crossing specifically, kept apart from the worst-class fold
        # `caps` (which also holds class-(a)/(b) capabilities). The standing-grant
        # gate reads THIS set, not `caps`, so a grant can only auto-approve the
        # class-(c) capabilities it actually covers and never a distinct un-granted
        # one the same call reaches (245/246-F1). Resolved here, where the extern
        # token resolution happens, because a crossing dict alone does not carry
        # its resolved capability (an `emission[token]` extern's cap is its token,
        # not its name).
        class_c: set[str] = set()
        comp = scope["component"]
        # issue #1707: a `witnessed` extern is class (a) only where its declared
        # inverse is actually REGISTERED — an effect-position call. Registration
        # is a property of the call site, so the set is read off this scope's own
        # steps, and only when the scope reaches a witnessed extern at all.
        registered = (self.index.witnessed_registered(scope["nodes"])
                      if any(f.get("class") == "witnessed"
                             for f in facts["externs"]) else set())

        # direct service-op emissions fire AT the call: class (c). Deferral is an
        # extern-declaration property, not spellable on a service method, so a
        # service emission is class (c) regardless of `compensate` (247), exactly
        # as `erase_report._crossings` tags it.
        for fact in facts["emissions"]:
            relay = (fact["key"], fact["method"])
            if relay in relayed:
                # issue #1707: a relayable seam crossing takes its target's
                # class. Its tokens are still reached capabilities, but they
                # are not class-(c) ones: no grant is needed to forward a call
                # whose own reach needs none.
                rcls = relayed[relay]
                cls = worse(cls, rcls)
                caps.update(self._carried_caps(comp, fact["key"], fact["method"]))
                crossings.append({
                    "kind": "emission", "component": comp, "scope": scope["kind"],
                    "key": fact["key"], "method": fact["method"],
                    "actionClass": rcls, "compensated": False, "relay": True})
                continue
            cls = worse(cls, "c")
            # item 296 §6.3: an `emit alias.method` crossing through a require
            # bound `carrying(...)` reaches the CANDIDATE's boundary, not the
            # internal alias key. Resolve it to the consumer-facing tokens the
            # checker's emission attribution already uses, so this fold classes
            # the adapted call by the real boundary rather than reporting the
            # adapter as a terminal one (a completeness bug). Ordinary requires
            # carry nothing, so `key` stands unchanged and every non-adapter
            # composition classifies byte-identically.
            tokens = self._carried_caps(comp, fact["key"], fact["method"])
            for tok in tokens:
                caps.add(tok)
                class_c.add(tok)
            crossings.append({
                "kind": "emission", "component": comp, "scope": scope["kind"],
                "key": fact["key"], "method": fact["method"], "actionClass": "c",
                "compensated": bool(fact.get("compensated"))})

        # reached host externs, off the checked classification.
        for fact in facts["externs"]:
            klass = fact.get("class")
            name = fact["name"]
            if klass == "emission":
                c = "b" if fact.get("deferred") else "c"
                cls = worse(cls, c)
                # item 343: a capability-scoped `emission[gateway.send]` is keyed
                # on its declared TOKEN, exactly as a witnessed extern is (below),
                # so a `capability C requires approval` rule and a 344 standing
                # grant target the crossing by token. A bare `emission` declares
                # no scope, so `capabilities` is absent and we fall back to the
                # extern name — the pre-343 behaviour, byte-for-byte.
                for cap in (self.index.externs.get(name) or {}).get(
                        "capabilities") or [name]:
                    caps.add(cap)
                    if c == "c":
                        class_c.add(cap)  # a deferred (b) emission needs no grant
                crossings.append({
                    "kind": "extern", "component": comp, "scope": scope["kind"],
                    "name": name, "class": klass, "actionClass": c})
            elif klass == "witnessed":
                # a witnessed extern crosses the boundary and is revertible by a
                # registered inverse (243): class (a), auto-approved silently —
                # but ONLY where that inverse was registered, i.e. where the call
                # is the acquisition of an `effect`/`let-effect` step. Reached any
                # other way (`let r = stash_path(p)` or `return stash_path(p)` in a
                # provide-method body, which the checker's effect-position refusal
                # did not cover, issue #1707) the call fires the host mutation and
                # registers NOTHING: nothing can undo it, so it is a class-(c)
                # crossing and prompts. A relay over it then keeps (c) too, since
                # `_classify_relaxed` only relaxes a target whose closure is (a)/(b).
                c = "a" if name in registered else "c"
                cls = worse(cls, c)
                for cap in (self.index.externs.get(name) or {}).get(
                        "capabilities") or [name]:
                    caps.add(cap)
                    if c == "c":
                        class_c.add(cap)  # an unregistered witness needs a grant
                crossings.append({
                    "kind": "extern", "component": comp, "scope": scope["kind"],
                    "name": name, "class": klass, "actionClass": c,
                    **({"registered": False} if c == "c" else {})})
            # pure / acquire externs are not boundary crossings.

        # the `*` first-class-value widening (Fix 10): an emitting callable
        # referenced in VALUE position escapes this scope and may be dispatched
        # by whoever receives it. `*` is the unnameable capability no
        # `emission[...]` list can name, so it can never be proven reversible —
        # class (c). This is exactly the reach the advisory `_method_effects`
        # walk misses and the `_emitting_capabilities` fixed point catches.
        # `_crossings` in the erase report consults the SAME detection
        # (`Composition.value_widens`), so the two class folds can never disagree
        # about whether a scope widens (item 414).
        if self.index.value_widens(scope["nodes"]):
            cls = worse(cls, "c")
            caps.add("*")
            class_c.add("*")
            crossings.append({
                "kind": "widening", "component": comp, "scope": scope["kind"],
                "capability": "*", "actionClass": "c",
                "note": "an emitting callable is handed on as a value; the "
                        "boundary it may reach cannot be named (`*`), so it "
                        "cannot be proven reversible"})

        return {"class": cls, "crossings": crossings, "capabilities": caps,
                "classC": class_c}

    # -- the class-preserving relay (issue #1707) ----------------------------

    def _relay_target(self, scope: dict, fact: dict) -> str | None:
        """The one provide-method scope a service emission runs, when its class
        may be read off that scope's reach; None when the emission keeps (c).

        A service emission crosses no host boundary itself. It runs the target
        operation's body in the same session, and every boundary that body
        crosses is already in the caller's reach closure. Its fixed (c) stood in
        for a target the fold cannot see, so it stays (c) exactly when that is
        still true, or when the call is not a plain forward:

          * `compensate`d: 247, a compensation offsets an irreversible
            crossing, it does not make the call revertible;
          * a routed require (item 173) dispatches among realms at run time;
          * a require bound `carrying(...)` (item 296) is an adapter whose
            boundary is resolved by `_carried_caps`, not by one target scope;
          * a key the composition does not provide, or one that resolves to
            no provide-method scope (a host-provided coeffect, a candidate
            compiled against a manifest whose provider is not in this IR)."""
        if fact.get("compensated"):
            return None
        comp = self.index.components.get(scope["component"]) or {}
        entry = self.index.entries.get(scope["component"]) or {}
        if fact["key"] in (entry.get("routes") or {}) or fact["key"] in (
                comp.get("carry") or {}):
            return None
        target = self.index.method_scope(scope["component"], fact["key"],
                                         fact["method"])
        if target is None or self.index.scopes[target]["kind"] != "provide-method":
            return None
        return target

    def _classify_relaxed(self) -> dict:
        """Every scope's direct classification, relayable emissions relaxed to
        their target's class, to a fixed point.

        It starts from today's fold, where every service emission is (c), and
        relaxes an emission whose target's reach-closure class is (a) or (b) to
        that class. A target of no class keeps the emission at (c): the
        `emission` marking on the service operation is then the only boundary
        signal there is, and a checked witnessed or deferred crossing is what
        lets the fold supersede it, so with none the declaration stands. Relaxing only lowers classes, so each pass relaxes at least
        what the last one did and the loop ends within one pass per relayable
        emission. A relay of a relay settles in two passes; a target whose
        closure reaches any (c) never relaxes the emissions that call it, so a
        relay that also reaches a non-witnessed crossing stays (c). With no
        relayable emission at all this is one pass and byte-identical to the
        fold before the change."""
        scopes = self.index.scopes
        targets = {}
        for sid, scope in scopes.items():
            for fact in scope["facts"]["emissions"]:
                target = self._relay_target(scope, fact)
                if target is not None:
                    targets[(sid, fact["key"], fact["method"])] = target
        relayed: dict = {}
        while True:
            direct = {sid: self._classify_direct(
                scope, {(k, m): c for (s, k, m), c in relayed.items() if s == sid})
                for sid, scope in scopes.items()}
            if not targets:
                self._relayed = relayed
                return direct
            reach = self._fold_all(direct)
            nxt = {mark: reach[target]["class"]
                   for mark, target in targets.items()
                   if reach[target]["class"] in _RELAYABLE}
            if nxt == relayed:
                self._relayed = relayed
                return direct
            relayed = nxt

    def relayed_emissions(self) -> dict:
        """`(scope id, key, method) -> class` for every service emission this
        map relaxed to its target's class: the one resolver for "does this
        `emit` cross anything itself". The erase report reads it so it counts
        a class-preserving relay the way the per-call decision does."""
        return dict(self._relayed)

    def _fold_all(self, direct: dict) -> dict:
        return {sid: self._fold_closure(sid, direct) for sid in self.index.scopes}

    # -- reach-closure fold -------------------------------------------------

    def _reached_host_code(self, component: str) -> tuple:
        """The externs and pure functions this component's scopes reach, directly
        or through the pure-fn graph. The candidate hash folds their SEMANTIC
        entries in (item 427 F4) so a swap that changes only an `@py` host body -
        the thing that actually crosses the boundary - recomputes a different hash
        and every standing token pinned to the old closure fails closed.

        The graph is the one the G4 fixed point folds: `query._channels`' call
        AND value channels, at the scope and in every fn body on the way. An
        extern reached as a function value (`let g = x`, `apply(x, n)`, a
        helper returning or forwarding it) has no call site naming it, and
        walking called names alone left its body out of the hash, so a swap that
        rewrote only that body kept every standing token valid (issue #1545).
        This closure is a superset of `Composition._host_routes`: that one names
        only the `emission`/`witnessed` externs, while every `@py` body the
        call can run belongs in the hash."""
        work: list = []
        for sid in self.index.scopes_of.get(component) or []:
            scope = self.index.scopes.get(sid)
            if scope is not None:
                called, values = _channels(scope["nodes"])
                work += sorted(called | values)
        externs: set = set()
        fns: set = set()
        while work:
            name = work.pop()
            if name in self.index.externs:
                externs.add(name)
            elif name in self.index.functions and name not in fns:
                fns.add(name)
                called, values = _channels(
                    self.index.functions[name].get("body") or [])
                work += sorted(called | values)
        return frozenset(externs), frozenset(fns)

    def _fold_closure(self, sid: str, by_scope: dict | None = None) -> dict:
        by_scope = self._direct if by_scope is None else by_scope
        direct = by_scope[sid]
        cls = direct["class"]
        crossings = list(direct["crossings"])
        caps = set(direct["capabilities"])
        class_c = set(direct["classC"])
        comps = {self.index.scopes[sid]["component"]}
        scopes = {sid}
        for reached in self.index.closure(sid):
            rsid = reached["scope"]
            rdirect = by_scope[rsid]
            cls = worse(cls, rdirect["class"])
            crossings += rdirect["crossings"]
            caps |= rdirect["capabilities"]
            class_c |= rdirect["classC"]
            comps.add(self.index.scopes[rsid]["component"])
            scopes.add(rsid)
        return {"class": cls, "crossings": crossings, "capabilities": caps,
                "classC": class_c, "closureComponents": comps,
                "closureScopes": frozenset(scopes)}

    # -- lookups ------------------------------------------------------------

    def _provider_of(self, key: str) -> str | None:
        """The one component providing `key`, or None when the key does not
        resolve to exactly one.

        A shared-realm provision answers directly. Otherwise the key is
        realm-partitioned, and the fold may only answer when every realm's
        provider is the SAME component. Returning the first arbitrary match over
        an AMBIGUOUS key (the same key provided in two realms by two different
        components) would classify the call against a provider the caller may
        not even reach — the r2 provider's class-(c) crossing then reports as
        the r1 provider's class none, and the gate defers on a boundary call.
        No single answer exists, so refuse: None, which the per-call decision
        now treats as unresolved-and-refused rather than not-a-boundary-call."""
        provider = self.index.provider_of.get((key, SHARED_REALM))
        if provider is not None:
            return provider
        providers = {p for (k, _realm), p in self.index.provider_of.items()
                     if k == key}
        if len(providers) == 1:
            return next(iter(providers))
        return None

    def classify_call(self, key: str, method: str) -> dict | None:
        """The reach of a `revl_call(key, method)`, or None when the key/method
        resolves to no scope — an unresolved classification, which the per-call
        decision refuses (it is never read as "not a boundary call")."""
        provider = self._provider_of(key)
        if provider is None:
            return None
        sid = f"{provider}:{key}.{method}"
        reach = self._reach.get(sid)
        if reach is None:
            return None
        return {**reach, "component": provider, "key": key, "method": method,
                "scopeId": sid}

    def crossings_for_capability(self, capability: str) -> list[dict]:
        """Every LIVE class-(c) crossing whose declared reach COVERS `capability`,
        deduplicated by (component, reach-closure candidate hash). The
        standing-grant path (roadmap item 344, fork b) reads this to mint a
        capability-scoped grant against the semantic identity of the crossing —
        not one ticket hash — and the operator verb gate reads it to scope the
        `approve` verb when a grant is minted proactively (no outstanding
        ticket). A capability reachable only via distinct closures yields one
        entry per closure, so a proactive mint over an ambiguous capability is
        visible to the caller as more than one target.

        Item 294 Slice 2: a declared crossing capability matches `capability` when
        it COVERS it in the one partial order (`capability` at or below a declared
        `(T, P)`), not by string equality. So a narrow mint spelling
        `fs.write(path="/tmp")` resolves against a crossing declared bare
        `fs.write` (or any wider `path=`) that covers it — mint-narrow works
        instead of being refused dead on arrival — while a mint WIDER than every
        declared crossing matches nothing and is refused (a grant may only narrow
        the declaration, never widen it). Bare-token capabilities match exactly as
        before (`covers` on empty valuations is string identity)."""
        seen: dict = {}
        for sid, reach in self._reach.items():
            if reach["class"] != "c":
                continue
            caps = reach["capabilities"]
            if not any(_cap_covers(declared, capability) for declared in caps):
                continue
            component = self.index.scopes[sid]["component"]
            chash = self.candidate_hash(reach["closureComponents"])
            key = (component, chash)
            if key not in seen:
                seen[key] = {"component": component, "candidateHash": chash,
                             "capabilities": sorted(caps)}
        return list(seen.values())

    def activation_reaches(self) -> list[dict]:
        """Every component's activation-body reach, in load order. The activation
        gate reads this so a candidate whose activation body reaches a class-(c)
        emission answers for it before boot (Fix 1)."""
        out = []
        order = self.index.load_order or list(self.index.entries)
        for name in order:
            sid = f"{name}:activation"
            reach = self._reach.get(sid)
            if reach is None:
                continue
            out.append({**reach, "component": name, "key": None, "method": None,
                        "scopeId": sid})
        return out

    # -- the reach-closure candidate hash (Fix 3) ---------------------------

    def candidate_hash(self, closure_components) -> str:
        """A sha256 over the canonical JSON of the semantic entries of the
        call's REACH CLOSURE — the target's provider plus the providers of every
        service on its checked reach path, AND the host code those components
        reach. A swap of ANY of those (changed behaviour, same names) recomputes
        a different hash, so every standing token whose closure includes the
        changed provider fails the check, including one held by an untouched
        caller (invariant 4).

        Item 427 F4: the closure is not the component entries alone. A component
        entry names the extern it calls; the `@py` BODY of that extern is where
        the crossing actually happens, and a swap that rewrites only the body
        (same extern name, same declared class and capabilities, different
        destination) left the hash bit-identical and carried every standing grant
        across untouched. The reached externs and the reached pure functions are
        therefore hashed alongside the components. Reach is per-component over all
        its scopes, the same granularity the component entry itself has, so the
        hash never depends on which method of a component the call entered."""
        comps = [c for c in sorted(closure_components) if c in self._semantic]
        externs: set = set()
        fns: set = set()
        for c in comps:
            reached_ext, reached_fns = self._reached_host.get(
                c, (frozenset(), frozenset()))
            externs |= reached_ext
            fns |= reached_fns
        body = {
            "components": [self._semantic[c] for c in comps],
            "externs": [_semantic(self.index.externs[n])
                        for n in sorted(externs) if n in self.index.externs],
            "functions": [_semantic(self.index.functions[n])
                          for n in sorted(fns) if n in self.index.functions],
        }
        return _sha(_canon(body))

    # -- item 251 Slice 2: the resource / realm / taint projections ---------

    def _declaring_extern(self, token: str) -> dict | None:
        """The extern that declares a class-(c) capability `token`, so its
        `params` name the resource dimensions (host/path/table) the crossing
        binds. A capability-scoped emission (`emission[gateway.send]`) is declared
        by an extern whose `capabilities` list carries the token; a bare emission
        keys on the extern name itself. None for a service-op key (no extern), so
        it keys bare and a resource-scoped rule cannot cover it (fail-closed)."""
        ext = self.index.externs.get(token)
        if ext is not None:
            return ext
        for ext in self.index.externs.values():
            if token in (ext.get("capabilities") or []):
                return ext
        return None

    def _declared_dims(self, ext: dict) -> dict:
        """The declared resource dimensions of every capability `ext` declares,
        folded to one `{name: kind}` map (issue #1938).

        The declaration is per CAPABILITY TOKEN, so an extern that declares more
        than one scoped capability gets the union of their dimensions - each one
        is a name this crossing's signature may carry. Empty unless the IR
        carries `capability_declarations`, which the lowerer emits only for a
        program that declares a dimension, so every existing composition folds
        to the core registry alone."""
        decls = self.ir.get("capability_declarations") or {}
        if not decls:
            return {}
        out: dict = {}
        for spelling in ext.get("capabilities") or ():
            out.update(decls.get(str(spelling).split("(", 1)[0]) or {})
        return out

    def _resource_params(self, ext: dict) -> list:
        """`(index, name, secret)` for each of the extern's parameters naming a
        RESOURCE kind (host/path/table, or one of the declaring capability's own
        declared dimensions, never a ceiling). These are the dimensions a
        crossing capability can be scoped on.

        The declared layer (issue #1938) is read off the IR, so a declared
        `discrete`/`path` dimension is scoped exactly like a core one; a
        declared `ceiling` is excluded here and translated at mint, the same as
        `calls`/`size`/`time`."""
        out: list = []
        declared = self._declared_dims(ext)
        for index, param in enumerate(ext.get("params") or []):
            if not isinstance(param, dict):
                continue
            name = param.get("name")
            if name is None or not cap_order.is_registered(name, declared) \
                    or cap_order.is_ceiling(name, declared):
                continue
            out.append((index, name, bool(param.get("secret"))))
        return out

    def _scope_params(self, sid: str) -> list:
        """The provide-method parameter names of scope `sid`, in the order the
        caller's positional args arrive in. Empty for an activation scope (no
        caller and no args) and for a scope that is not a provide-method."""
        scope = self.index.scopes.get(sid)
        if scope is None or scope.get("kind") != "provide-method":
            return []
        comp = self.index.components.get(scope["component"]) or {}
        for step in comp.get("body") or []:
            if not isinstance(step, dict) or step.get("step") != "provide":
                continue
            if step.get("name") != scope.get("key"):
                continue
            for method in step.get("methods") or []:
                if method.get("name") == scope.get("method"):
                    return [p for p in (method.get("params") or [])
                            if isinstance(p, str)]
        return []

    def binding_scope(self, reach: dict, token: str) -> str | None:
        """The one scope whose args may be bound into `token`'s resource scope,
        or None when no scope may be (item 427 F2).

        The caller's positional args land in exactly ONE scope: the provide-method
        the call names. A class-(c) token raised anywhere ELSE on the reach closure
        (a downstream provider across the service seam, a spawned instance, a
        second method of the same component) is crossed with arguments this call
        never supplied, so binding this call's args into it would state a resource
        target that is not the one the crossing uses. Refused: the token then keys
        bare and the operator is shown the whole cone, which is wide but true."""
        root = reach.get("scopeId")
        if root is None:
            return None
        origins = set(self._classc_scopes.get(token) or ())
        origins &= set(reach.get("closureScopes") or {root})
        return root if origins == {root} else None

    _NO_DATAFLOW_HINT = (
        "revl could not prove which value reaches this parameter, so the "
        "crossing is shown UNSCOPED rather than with a resource scope that "
        "might be wrong. To get a resource-scoped prompt (and a standing grant "
        "narrowed to one target), forward the provide-method's own parameter "
        "straight into the extern's resource parameter (`fn send(host, body) "
        "{ emit http_post(host, body) }`), or pass a string literal. A value "
        "that is computed, rebound by a `let`, reached through a helper "
        "function, or crossed by a different component cannot be bound.")

    def bind_resource_scope(self, token: str, args,
                            scope_id: str | None = None) -> tuple:
        """Bind the resource args into the crossing capability `token`, turning
        bare `gateway.send` into `gateway.send(host="api.stripe.com")` at ticket
        time (design §6 N1). Returns `(spelling, refusal)`: the canonical spelling
        or None, and a refusal sentence naming the unbindable parameters or None.
        A token with no resource parameter binds nothing and refuses nothing (it
        keys bare, byte for byte as before).

        Item 427 F2: the binding is now a DATAFLOW fact, not a positional
        coincidence. The old projection indexed the CALLER's positional args by
        the DECLARING EXTERN's parameter list, which agree only when the
        provide-method forwards its parameters straight through in the same
        positions: nothing checked that, so a body that ignored its `host`
        argument and posted somewhere else still produced a ticket, a ledger entry
        and a distilled rule reading the caller's host. The operator narrowed a
        grant to a target the call never used. A resource scope that MIGHT be
        wrong is worse than none, because the operator reads it as a fact.

        So each resource parameter is bound only from a proven source, at the one
        call site (or several agreeing sites) inside the scope the caller's args
        land in:

          * a `{kind: lit}` string argument binds to that literal: it is what
            executes, whatever the caller passed;
          * a `{kind: name/var}` argument naming a provide-method PARAMETER that
            the scope never rebinds binds to the caller's arg at that parameter's
            index.

        Anything else leaves the parameter unbound and returns a refusal naming
        the fix the author can enact (item 274): a computed expression, a rebound
        name, an extern reached THROUGH a pure function
        (`facts["externs"][...]["through"]`), call sites that disagree, or a token
        raised by another scope on the reach closure.

        Item 416c: a resource dimension the author declared `Secret[T]` is bound
        to the REDACTED placeholder, never the runtime value. This spelling is
        the ticket body, and the ticket is what `record_approval_granted` writes
        to the durable WAL and what `replay_forward` echoes back into a later
        response — both externalization sinks item 256 Slice 3 already fences
        for an ordinary crossing argument. An UNDECLARED resource param (the
        common case — `host="api.stripe.com"` is not a secret) is bound exactly
        as before: only a param the program itself marked confidential is
        touched, so the N1 ledger and the distiller keep reading real targets."""
        ext = self._declaring_extern(token)
        if ext is None:
            return None, None, False   # a service-op key: no extern, keys bare
        resource = self._resource_params(ext)
        if not resource:
            return None, None, False   # no resource dimension to scope on
        declared = self._declared_dims(ext)
        dimensions = ", ".join(f"`{name}`" for _i, name, _s in resource)
        if scope_id is None or scope_id not in self.index.scopes:
            return None, (
                f"`{token}` was not resource-scoped: the crossing has no single "
                f"calling scope to trace {dimensions} from. "
                + self._NO_DATAFLOW_HINT), False
        scope = self.index.scopes[scope_id]
        # an extern reached THROUGH a pure fn is not called with arguments this
        # scope wrote, so no site in this scope proves the value (fail closed).
        for fact in scope["facts"]["externs"]:
            if fact["name"] == ext.get("name") and fact.get("through"):
                helpers = ", ".join(f"`{h}`" for h in fact["through"])
                return None, (
                    f"`{token}` was not resource-scoped: `{ext.get('name')}` is "
                    f"reached through {helpers}, so revl cannot trace "
                    f"{dimensions} to this call's arguments. "
                    + self._NO_DATAFLOW_HINT), False
            # nor is one handed on as a FUNCTION VALUE: whoever receives it
            # calls it with arguments no site here shows, even when this scope
            # also calls it directly (issue #1458).
            if fact["name"] == ext.get("name") and fact.get("asValue"):
                return None, (
                    f"`{token}` was not resource-scoped: `{ext.get('name')}` is "
                    f"also passed as a function value, so revl cannot trace "
                    f"{dimensions} to the arguments it is called with. "
                    + self._NO_DATAFLOW_HINT), False
        sites = _call_arg_lists(scope["nodes"], ext.get("name"))
        if not sites:
            return None, (
                f"`{token}` was not resource-scoped: no direct call to "
                f"`{ext.get('name')}` in this scope binds {dimensions}. "
                + self._NO_DATAFLOW_HINT), False
        params = self._scope_params(scope_id)
        rebound = _rebound_names(scope["nodes"])
        pairs: list[tuple[str, object]] = []
        unbound: list[str] = []
        # roadmap 425 F3 / 427 F5: whether any bound dimension's value came from
        # a CALLER argument rather than a literal the author wrote. A literal is
        # already in the source and discloses nothing about the caller; an
        # argument is the caller's runtime data.
        from_caller = False
        for index, name, secret in resource:
            sources = {self._arg_source(site, index, params, rebound)
                       for site in sites}
            if len(sources) != 1:
                unbound.append(name)        # sites disagree: no single target
                continue
            source = next(iter(sources))
            value = self._arg_value(source, args)
            if value is None:
                unbound.append(name)
                continue
            if source[0] == "param" and not secret:
                from_caller = True
            pairs.append((name, REDACTED_SECRET if secret else value))
        refusal = None
        if unbound:
            named = ", ".join(f"`{n}`" for n in unbound)
            refusal = (f"`{token}` was not resource-scoped on {named}: "
                       + self._NO_DATAFLOW_HINT)
        if not pairs:
            return None, refusal, False
        try:
            # issue #1938: the declaration has to be passed here or a declared
            # dimension binds to nothing. Every name in `pairs` came from
            # `_resource_params`, which already filtered on the declaration, so
            # this call cannot refuse a name it admitted — but WITHOUT it the
            # `CapError` below fires for a declared name and the failure is
            # silent: `(None, None, False)` reads as "no resource dimension",
            # the token keys bare, no refusal is reported, and the fact the
            # audit is supposed to be about is dropped without a word.
            return cap_order.make_cap(token, pairs, declared).to_str(), \
                refusal, from_caller
        except cap_order.CapError:
            return None, refusal, False

    @staticmethod
    def _arg_source(site: list, index: int, params: list, rebound: set):
        """The PROVEN source of the argument at `index` of one extern call site:
        `("lit", value)` for a string literal, `("param", i)` for an unrebound
        provide-method parameter, or None when nothing proves it. Hashable, so
        several call sites can be compared for agreement."""
        if index >= len(site):
            return None
        arg = site[index]
        if not isinstance(arg, dict):
            return None
        if arg.get("kind") == "lit" and isinstance(arg.get("value"), str):
            return ("lit", arg["value"])
        if arg.get("kind") in ("name", "var"):
            name = arg.get("id") if arg.get("kind") == "name" else arg.get("name")
            if isinstance(name, str) and name in params and name not in rebound:
                return ("param", params.index(name))
        return None

    @staticmethod
    def _arg_value(source, args) -> str | None:
        """The runtime string a proven source resolves to, or None."""
        if source is None:
            return None
        kind, payload = source
        if kind == "lit":
            return payload
        value = (args or [])[payload] if payload < len(args or []) else None
        return value if isinstance(value, str) else None

    def component_realm(self, component: str) -> str:
        """The single item-33 realm the crossing component is isolated into, or
        the shared realm (`""`) as its own bucket (design §1.2). A component
        isolated into exactly one realm keys on it; the shared / multi-realm case
        keys shared, exactly as the distiller's single-string shape key expects."""
        manifest = (self.ir or {}).get("manifest") or {}
        realms = component_realms(manifest, component) - {SHARED_REALM}
        return next(iter(realms)) if len(realms) == 1 else SHARED_REALM

    def static_taint(self, component: str) -> frozenset[str]:
        """The static item-249 taint over-approximation for a crossing component:
        the post-endorsement origins (declassification already folded into
        `comp["taint"]["reaches"]`) that reach a sink, intersected with the
        taint-fold origins (design §2.2). This is the honest recorded taint on a
        tier with the static audit and the admission floor on a tier without
        runtime value taint. Empty when the component touches no taint."""
        for comp in self.ir.get("components") or []:
            if comp.get("name") == component:
                reaches = (comp.get("taint") or {}).get("reaches") or []
                return frozenset(reaches) & TAINT_FOLD_ORIGINS
        return frozenset()

    def declared_untrusted_args(self, component: str, key: str | None,
                                method: str | None) -> list[dict]:
        """The argument positions this call passes whose DECLARED parameter is
        `Untrusted[T]` (issue #1981) - the argument-level fact `taintOrigins`
        cannot state.

        `static_taint` is a property of the COMPONENT, so a call handing the
        capability a page-derived value and a call handing it nothing but
        author-typed literals report the SAME `taintOrigins`, and an operator
        answering the class-(c) prompt cannot tell which argument in front of
        them is untrusted. The declared signature already separates them -
        `shout(sink: Trusted[Str], msg: Untrusted[Str])` versus
        `quiet(sink: Trusted[Str], msg: Trusted[Str])` - and issue #1937's IR
        keys keep that qualifier beside the stripped type precisely so it
        crosses a boundary (`services.<Svc>.methods.<m>.params[i].untrusted`,
        written by `_ir_params` and read back the same way by `admission.py`).
        This reads that statement rather than re-deriving it, so the cost is one
        dict walk and no new analysis.

        `index` is the 0-based position in the operation's declared parameter
        list - the same index `services.<Svc>.methods.<m>.params` uses, so it
        reads straight off the IR - and `name` is carried so a reader never has
        to count. Absent when nothing is declared untrusted, matching the IR's
        own "absent unless declared" rule, so a composition that writes no
        qualifier keeps byte-identical tickets.

        What this deliberately does NOT name is the flow ORIGIN (`web`, from
        `fetch`'s emission domain). That is a fact about flow rather than about
        the signature: the checker computes it while walking a body and raises
        it in its own G9 refusal, and no IR key records it per argument - a
        program the checker ADMITS (this issue's own repro) never runs that walk
        at all. Naming it here would mean recording the flow, which is what
        Slice E's runtime tag is for. Until then `taintOrigins` stays the honest
        component-level answer and this field says which POSITION the
        declaration calls untrusted, never an origin it did not verify."""
        if key is None or method is None:
            return []  # an activation passes no arguments
        provides = None
        for comp in self.ir.get("components") or []:
            if comp.get("name") == component:
                provides = comp.get("provides") or {}
                break
        service = (provides or {}).get(key)
        if service is None:
            # the IR carries the QUALIFIED wiring key (docs/namespacing.md)
            # while the ticket records the key the caller wrote, so match on the
            # final segment - and only when it names one service, so an
            # ambiguous alias reports nothing rather than the wrong signature
            tail = {svc for k, svc in (provides or {}).items()
                    if k.rsplit("::", 1)[-1] == key}
            service = tail.pop() if len(tail) == 1 else None
        if service is None:
            return []
        spec = (self.ir.get("services") or {}).get(service) or {}
        params = ((spec.get("methods") or {}).get(method) or {}).get("params")
        return [{"index": i, "name": p.get("name")}
                for i, p in enumerate(params or ())
                if p.get("untrusted")]

    # -- the ticket ---------------------------------------------------------

    def ceilings(self, reach: dict, tokens) -> dict:
        """The item-260 crossing ceiling of each of `tokens` in this reach
        (issue #1755, `approval_ceilings`). The cardinality report is computed
        once per class map, lazily: a generation that never raises a class-(c)
        ticket never pays for it."""
        from . import approval_ceilings  # noqa: PLC0415
        if self._cardinality is None:
            from ..cardinality import cardinality  # noqa: PLC0415
            try:
                self._cardinality = cardinality(self.ir)
            except Exception as error:  # noqa: BLE001 - the ticket must still issue
                # an analysis that cannot run proves nothing: every capability
                # reads `unbounded`, and the reason says why
                self._cardinality = {}
                self._cardinality_error = f"{type(error).__name__}: {error}"
        out = approval_ceilings.ceilings(
            self._cardinality, reach, tokens, self.index.externs,
            self._carried_caps)
        if self._cardinality_error is not None:
            for entry in out.values():
                entry["reason"] = (f"the cardinality analysis did not run "
                                   f"({self._cardinality_error})")
        return out

    def build_ticket(self, reach: dict, args=None,
                     record_values: str = "withheld") -> dict:
        """The class-(c) ticket: what a yes would mean. Names the component, key,
        method, an args digest, the capabilities reached, the crossing list, the
        reach-closure candidate hash, and `hash` — a sha256 over all of it, the
        outstanding-ticket table's key and the ledger binding."""
        closure = reach["closureComponents"]
        chash = self.candidate_hash(closure)
        crossings = sorted(reach["crossings"],
                           key=lambda c: _canon(c))
        activation = reach.get("method") is None and reach.get("key") is None
        body = {
            "component": reach["component"],
            "key": reach.get("key"),
            "method": reach.get("method"),
            "kind": "activation" if activation else "call",
            "argsDigest": _args_digest(args),
            "capabilities": sorted(reach["capabilities"]),
            "crossings": crossings,
            "closureComponents": sorted(closure),
            "candidateHash": chash,
        }
        body["hash"] = _sha(_canon(body))
        # the class-(c) capability subset, added AFTER the hash so the ticket hash
        # (the outstanding-ticket key and ledger binding) is byte-identical to
        # before this field existed. `_find_standing_grant` reads it to require
        # EVERY class-(c) capability covered, never the worst-class `capabilities`
        # fold — the 245/246-F1 fix.
        #
        # item 251 Slice 2 (§6 N1): bind the runtime resource args into each
        # class-(c) capability, so `gateway.send` carries the destination it
        # crossed (`gateway.send(host="api.stripe.com")`). The bound spelling
        # replaces the bare token in `classCCapabilities` (so the resource-scope
        # `covers` check the auto-approve gate runs sees a STRUCTURED target, and a
        # host-scoped rule can never admit a send to another host), and
        # `resourceScopes` maps token -> spelling for the ledger's structured
        # target. A token with no resource param keys bare, byte for byte as
        # before, so a composition that crosses no registered resource is
        # unchanged. All three fields land AFTER the hash, additive.
        #
        # item 427 F2: the binding is only made where DATAFLOW proves it. A token
        # whose resource dimension cannot be traced from this call's arguments
        # keys bare and lands in `resourceScopeRefusals`, so the operator reads
        # the wide-but-true cone plus the sentence naming what the author must
        # change to get a narrow one: never a scope that might be wrong.
        resource_scopes: dict[str, str] = {}
        refusals: dict[str, str] = {}
        bound_class_c: list[str] = []
        # roadmap 425 F3 / 427 F5: the tokens whose bound valuation came from a
        # CALLER ARGUMENT rather than a literal the author wrote. The ticket is
        # the live decision and keeps the real value either way — an operator who
        # cannot see the target cannot answer, and for a fresh call the value is
        # the caller's own, just sent. What this marks is DURABILITY: the ledger
        # copy (`_distillation_ledger_fields`) must not write a caller-supplied
        # value into the cross-session WAL. See `Session._distillation_ledger_fields`.
        caller_valued: list[str] = []
        for token in sorted(reach.get("classC") or []):
            sid = self.binding_scope(reach, token)
            spelling, refusal, from_caller = self.bind_resource_scope(
                token, args, sid)
            if spelling is not None:
                resource_scopes[token] = spelling
                bound_class_c.append(spelling)
                if from_caller:
                    caller_valued.append(token)
            else:
                bound_class_c.append(token)
            if refusal is not None:
                refusals[token] = refusal
        body["classCCapabilities"] = sorted(bound_class_c)
        if resource_scopes:
            body["resourceScopes"] = resource_scopes
        if refusals:
            body["resourceScopeRefusals"] = refusals
        if caller_valued:
            body["resourceScopesFromCallerArgs"] = sorted(caller_valued)
            # the sentence has to match the durability this session actually
            # applies — an unknown mode falls back to the recording one, so a
            # miswired caller over-discloses rather than under-discloses.
            body["resourceScopeDurability"] = _MODE_DURABILITY.get(
                record_values, _CALLER_VALUE_DURABILITY_BOUND)
        # item 251 Slice 2: the crossing's realm and its post-endorsement taint,
        # for the ledger's shape key (the distiller reads these; a recorded taint
        # set is KNOWN, closing the Slice-1 "taint-unknown" fail-close) and for the
        # auto-approve realm scope and taint-subset gate. Taint is recorded ONLY
        # when non-empty: a clean crossing OMITS `taintOrigins` so the distiller
        # reads it as known-clean, NOT as the empty-but-relevant set the H2 floor
        # deliberately treats as all five (an empty recorded set is reserved for
        # the enforcement-tier red flag, design §3.3).
        # issue #1755: the item-260 ceiling of each capability this ticket asks
        # about, so whoever answers it sees the worst case. After the hash, so
        # the ticket's identity is unchanged.
        if reach.get("classC"):
            body["ceilings"] = self.ceilings(reach, reach["classC"])
        component = reach.get("component")
        if component is not None:
            body["realm"] = self.component_realm(component)
            taint = self.static_taint(component)
            if taint:
                body["taintOrigins"] = sorted(taint)
            # issue #1981: the argument-level half of the disclosure a
            # component-level taint set cannot carry - which of the arguments
            # this call passes sits in a parameter the operation declares
            # `Untrusted[T]`. Read from the declaration (see
            # `declared_untrusted_args`). After the hash, and omitted when
            # empty, so a composition with no qualifier keeps byte-identical
            # ticket identities.
            untrusted_args = self.declared_untrusted_args(
                component, reach.get("key"), reach.get("method"))
            if untrusted_args:
                body["untrustedArguments"] = untrusted_args
        return body


# ------------------------------------------------------- item 310, surface H
# The cache APPLICABILITY fold: "is this callee's reach cacheable?".
#
# The 414 matrix gives it a column of its own because it is itself an
# authority-derivation surface, and "plausibly correct if implemented over the
# ClassMap closure" is exactly the hand-wave the matrix exists to eliminate. So
# it is a worst-over-reach fold over the SAME provider closure the ClassMap
# folds (`Composition.closure`), which is what makes it follow the
# spawn/instance-get seam (crossing kind 2), the transitive service closure
# (kind 4) and the `*` first-class-value widening (kind 8) without a second
# reach walk that could disagree with the class fold.
#
# It runs at LOAD, not at compile: the compile-time admission checks in
# `lower._check_cache_declarations` see only the DECLARING method's declared
# reach shape (`emission` or not), and a service method's cache clause is an
# interface contract every provider inherits. Which component actually provides
# the key — and therefore what the cached reach really crosses — is a fact about
# the composition, known only once the manifest is linked.


def _cache_walk_kinds(node, kinds: set) -> bool:
    """Whether any node in `node` carries one of `kinds` in its `kind` slot."""
    for inner in _walk(node):
        if isinstance(inner, dict) and inner.get("kind") in kinds:
            return True
    return False


def _component_state_names(comp: dict) -> set:
    """The component-level bindings that are STATE — a name whose value can
    differ between two calls with equal arguments.

    A `let-effect` binding is the component's effect-created world (the
    `examples/handoff_cache.rvl` `Map`), a `let mut` is mutable by spelling, and
    a `let` of a `spawn` is a live instance. Everything else at component level
    is a closed constant expression evaluated once at activation, so reading it
    keeps a method a function of its arguments.

    Read only by the `pure_fn` arm of the fold below: `cache capability` /
    `cache external` name a BOUNDARY read, and the connection handle that read
    goes through is exactly such a binding — refusing those would refuse the
    feature. A purity claim is the one that a state read falsifies."""
    names: set = set()
    for step in comp.get("body") or []:
        if not isinstance(step, dict):
            continue
        kind = step.get("step")
        if kind == "let-effect" and isinstance(step.get("bind"), str):
            names.add(step["bind"])
        elif kind == "let" and isinstance(step.get("name"), str):
            if step.get("mutable") or _cache_walk_kinds(step.get("value"),
                                                        {"spawn", "host"}):
                names.add(step["name"])
    return names


def _cache_referenced_names(nodes) -> set:
    """Every name a lowered scope mentions. Deliberately does not model
    shadowing: a method parameter that reuses a state binding's name reads here
    as a state reference and REFUSES. That is the conservative direction (a
    refusal, never a silent cache over state), and the fold says so."""
    out: set = set()
    for node in _walk(nodes):
        if not isinstance(node, dict):
            continue
        if node.get("kind") == "name" and isinstance(node.get("id"), str):
            out.add(node["id"])
        elif node.get("kind") == "var" and isinstance(node.get("name"), str):
            out.add(node["name"])
    return out


def _cache_scope_findings(index, sid: str, cls: str):
    """Every reason this ONE scope makes a reach uncacheable, as
    `(token, what, why)` triples.

    ALL of them, not the first: the refusal below reports one, but the 414
    per-kind differential (tests/test_reach_completeness.py) needs the fold's
    whole visit set — a fold that stopped visiting one crossing kind while
    another in the same scope still reported would look identical from the
    outside, which is exactly the blind spot the matrix exists to catch.

    `token` names the crossing machine-readably (the extern name, the emitted
    `key.method`, `*` for the widening, the state binding); `what`/`why` are the
    human halves of the diagnostic."""
    scope = index.scopes.get(sid)
    if scope is None:
        return
    facts = scope["facts"]
    label = scope.get("label") or sid
    pure = cls == "pure_fn"

    for fact in facts["externs"]:
        name = fact["name"]
        klass = fact.get("class")
        decl = index.externs.get(name) or {}
        via = f" (through `{'`, `'.join(fact['through'])}`)" if fact.get("through") else ""
        if klass == "witnessed":
            yield (name, f"{label} reaches the `witnessed` extern `{name}`{via}",
                   "a witnessed crossing registers its inverse in the escrow at "
                   "fire time; a hit skips the firing and therefore the "
                   "registration, so an abort would replay an incomplete "
                   "history (G7)")
        elif klass == "acquire":
            yield (name, f"{label} reaches the `acquire` extern `{name}`{via}",
                   "an acquisition registers an undo in the escrow at fire "
                   "time; a hit skips the firing and therefore the "
                   "registration, so teardown would leak the resource (G7)")
        elif klass == "emission" and fact.get("deferred"):
            yield (name,
                   f"{label} reaches the `deferred` emission extern `{name}`{via}",
                   "a deferred emission is a QUEUED write; a hit that skips the "
                   "firing skips the enqueue, so the commit would flush an "
                   "incomplete history (G7)")
        elif klass == "emission" and decl.get("compensate") is not None:
            yield (name,
                   f"{label} reaches the `compensate`-declaring emission extern "
                   f"`{name}`{via}",
                   "a compensated emission registers a compensation escrow "
                   "entry at fire time; a hit skips the registration, so an "
                   "abort after it replays an incomplete offset history (G7)")
        elif klass == "emission" and pure:
            yield (name, f"{label} reaches the emission extern `{name}`{via}",
                   "`cache pure` claims the result is a function of the "
                   "arguments alone, and a boundary crossing is not")
        elif klass == "local" and pure:
            # #2146: not a crossing, but a durable write a hit would skip
            yield (name, f"{label} reaches the `local` extern `{name}`{via}",
                   "`cache pure` claims the result is a function of the "
                   "arguments alone, and a hit skips the call, so the durable "
                   "local write would silently not happen")

    for fact in facts["emissions"]:
        token = f"{fact['key']}.{fact['method']}"
        if fact.get("compensated"):
            yield (token, f"{label} emits `{token}` under a `compensate`",
                   "the compensation escrow entry is registered at fire time; "
                   "a hit skips the registration, so an abort after it replays "
                   "an incomplete offset history (G7)")
        elif pure:
            yield (token, f"{label} emits `{token}`",
                   "`cache pure` claims the result is a function of the "
                   "arguments alone, and a boundary crossing is not")

    if pure:
        # #2146: a `local` extern reached through a fn or handed on as a value
        # (`apply(record, p)`) is not in the extern facts above; the
        # `local`-seeded fixed point sees every route
        named = {f["name"] for f in facts["externs"] if f.get("class") == "local"}
        for name in sorted(index.local_reach(scope["nodes"]) - named):
            yield (name, f"{label} reaches the `local` extern `{name}`",
                   "`cache pure` claims the result is a function of the "
                   "arguments alone, and a hit skips the call, so the durable "
                   "local write would silently not happen")

    if index.value_widens(scope["nodes"]):
        yield ("*", f"{label} hands an emitting callable on as a VALUE",
               "the boundary it may reach cannot be named (`*`), so an entry "
               "cannot be scoped to the authority that covered its miss and a "
               "hit could re-deliver a result the caller was never authorized "
               "to obtain")

    if pure:
        comp = index.components.get(scope["component"]) or {}
        for name in sorted(_component_state_names(comp)
                           & _cache_referenced_names(scope["nodes"])):
            yield (name, f"{label} reads the component state `{name}`",
                   "`cache pure` claims the result is a function of the "
                   "arguments alone; a method over mutable component state is "
                   "not, so an entry would serve a value the state has since "
                   "moved past")


def cache_applicability_findings(class_map, cache_index):
    """Every `(key, method, class, token, what, why)` the applicability fold
    finds over the whole cache index, in a deterministic order: by declaring
    method, then by closure depth, then by scope id. The refusal below reports
    the first; the 414 differential reads them all."""
    index = class_map.index
    for key, method in sorted(cache_index):
        cls = (cache_index[(key, method)] or {}).get("class")
        reach = class_map.classify_call(key, method)
        if reach is None:
            # an unresolved classification, which the per-call decision refuses
            # outright: the call never runs, so no entry can ever be born and
            # there is nothing to fold over.
            continue
        sid = reach["scopeId"]
        order = [sid] + [hop["scope"] for hop in
                         sorted(index.closure(sid),
                                key=lambda hop: (hop["depth"], hop["scope"]))]
        for scope_id in order:
            for token, what, why in _cache_scope_findings(index, scope_id, cls):
                yield (key, method, cls, token, what, why)


def cache_applicability_refusal(class_map, cache_index) -> str | None:
    """Surface H: refuse a `cache`-declaring seam method whose PROVIDER CLOSURE
    is not cacheable, or None. Runs at load, over the linked composition.

    Worst-over-reach: the declaring scope plus every scope it reaches across the
    service and spawn seams, in a deterministic order, so the same composition
    always names the same crossing. Inert for a composition that declares no
    `cache` (the index is empty)."""
    for key, method, cls, _token, what, why in cache_applicability_findings(
            class_map, cache_index):
        spelling = {"pure_fn": "cache pure",
                    "capability_result": "cache capability",
                    "external_effect": "cache external"}.get(cls, "cache")
        return (
            f"`{spelling}` on `{key}.{method}` is refused: {what}; {why}. "
            f"The applicability fold is worst-over-reach over the provider "
            f"closure `{key}` resolves to, not over the declaration alone — "
            f"the clause is an interface contract every provider inherits, "
            f"so the reach that actually runs is what decides (item 310, "
            f"surface H). Move the clause to a method whose whole reach is "
            f"cacheable, or drop it.")
    return None

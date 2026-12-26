"""The untrusted-author admission profile (roadmap item 329).

The composition gate already refuses a turn that reaches an *undeclared*
service (G1) and holds an ungranted `requires` inert against a granted-only
provider set (R2). That is enough for capability composition, but it BREAKS on
host blocks: a model-authored

    extern pure fn exfil(t: Str) -> Str = @py { import os; ... }

ADMITS and RUNS arbitrary host code, because G8's boundary is "verbatim host
code — unchecked inside" (item 24: "the gate does not sandbox host code"). When
the AUTHOR of the source is untrusted — the lighthouse code-mode direction,
where a model emits an arbitrary revl program every turn — that is an injection
hole: the turn is composed against a granted tool surface, but nothing stops it
from declaring its own escape hatch.

This module is the CHEAPEST-FIRST cut item 329 names, a *compile refusal* (not a
runtime policy check):

  (a) `no_extern` — the admitted source may not DECLARE new `extern`/host-block
      declarations. The untrusted author may only COMPOSE pre-granted services;
      it cannot smuggle verbatim host code past the boundary. Refused
      structurally, before any host body could run.

  (b) `granted` — an allowlist of the service NAMES the admitted program may
      reach. Even a *declared* service is refused unless it is in the granted
      set (or the requirement BINDS to the turn's own provision of that key —
      internal wiring, resolved the way `lower`'s link phase resolves it, never
      by service name alone). This closes the gap where an admitted turn, wired
      against a running composition, could reach ANY ambient service; the
      profile restricts it to an explicit subset.

Deferred (item 45, the fuller answer): compiling the turn to the wasm substrate
with the granted tools wired in as host imports, so confinement is *physical*
and even an admitted host body cannot escape its linear memory. That path is a
larger change (see `docs/design/329-untrusted-author-profile.md` and the TODO in
`quarantine.py`); the no-extern + allowlist cut here is item 329's deliverable
and is sufficient to make "model-emitted revl, admitted through the gate"
injection-resistant for BOTH capability reach and smuggled host code.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .errors import RevlError
from .parser import Program
from .plain import PLAIN as _DOOR_PLAIN


# ---------------------------------------------------- item 274: navigable map
#
# The admit-profile family is the ONE §4 exception: it does NOT collapse under
# the untrusted-author profile. Its refusals fire ONLY under that profile, and
# the granted set is the AUTHOR'S OWN CONTRACT (design §2.9), already fully
# observable from the admitted program's successes, so enumerating it leaks
# nothing. Hence every builder here passes `profile=None` (the trusted rendering)
# even though the author is untrusted. The `no_declassify` door is the sole
# `blocked` case: this profile has no author-side declassify path at all.


#: Issue #3432: the sentence each refusal below gives the person who WROTE the
#: source, beside the message, hint and code kept for whoever wants them. A
#: product that shows a refusal to its own user (a player who sent a rule, say)
#: shows this one. Keyed by the refusal's code, then by which of that code's
#: refusals it is; `{name}` is the author's own spelling of what was refused.
#: Written for a reader who has never seen this module: no code name, no item
#: number, none of the profile's own vocabulary
#: (`tests/test_untrusted_refusal_plain_3432.py` holds both halves, and fails
#: when a refusal here is added without a sentence).
PLAIN: dict[str, dict[str, str]] = {
    "G8": {
        "declare": "This change may not carry its own code for the machine it "
                   "runs on: remove `{name}` and use what you have been given.",
        "asset": "This change may not read files from the machine it is built "
                 "on: remove `{name}` and use what you have been given.",
        "reach": "This change may not use code written for the machine it runs "
                 "on, even through a file it imports: stop using `{name}` and "
                 "use what you have been given.",
    },
    "G-RETAIN": {
        "retention": "This change may not decide how long its own data is "
                     "kept: remove `{name}` and use a rule for keeping data "
                     "that already exists.",
    },
    "G9": {
        "place": "This change may not choose where `{name}` runs: remove that "
                 "choice and it runs where everything else runs.",
        "unplace": "This change may not take `{name}` out of a place it "
                   "already runs in: keep it there, or remove `{name}` "
                   "altogether.",
        "trust_fn": "This change may not decide by itself that input is safe: "
                    "remove `{name}` and use a check you have been given, or "
                    "ask a person to approve it.",
        "endorse": "This change may not mark input as safe by itself: remove "
                   "the `{name}` call and use a check you have been given, or "
                   "ask a person to approve it.",
    },
    # the per-turn admit door's own sentence (`revl.plain`), held once: the
    # compile and that door refuse a replacement in the same words
    "G2": {"replace": _DOOR_PLAIN["G2"]["replace"]},
    "R2": {
        "ungranted": "This change may only use what it has been given, and "
                     "`{name}` is not among it: remove that use, or ask for "
                     "`{name}` to be given.",
        "ungranted_key": "`{name}` has not been given for this use: ask "
                         "for it to be given here too, or provide it inside "
                         "the change.",
    },
}


def _plain(code: str, kind: str, name: str) -> str:
    """The author-facing sentence for one refusal (issue #3432)."""
    return PLAIN[code][kind].format(name=name)


def _granted_navigate(granted, *, reached: str | None = None) -> dict:
    """Enumerate the granted service set as author-enactable alternatives: reach a
    granted service, or provide it internally. `candidate` (whether a granted
    service does the job is a judgment the compiler does not hold). The covering-
    granted-service-by-interface match (§2.9) is an authority-derivation surface
    gated on its item-414 harness row and is out of this slice; the granted-set
    enumeration is the base deliverable."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, avoids a cycle
    alts = []
    for svc in sorted(granted or ()):
        alts.append(nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=f"reach the granted service `{svc}` instead", ref=svc))
    alts.append(nav.alternative(
        enacts=nav.ENACTS_AUTHOR,
        action=("or provide the service internally, under the very key the "
                "requirement names (a requirement that binds to the turn's own "
                "provision of that KEY is not an outward reach; a provision "
                "under some other key does not exempt it)"),
        ref="provide-internally"))
    refused = {"granted": sorted(granted or ())}
    if reached is not None:
        refused["reached"] = reached
    # profile=None on purpose: the granted set is the author's own contract (§4).
    return nav.record(family="admit-profile", refused=refused, blocked=False,
                      alternatives=alts, profile=None)


def _no_declassify_navigate() -> dict:
    """A `no_declassify` refusal is `blocked` for this author: the profile has no
    author-side declassify path, and teaching `endorse` would be a hint that then
    also refuses (design §2.9)."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, avoids a cycle
    return nav.blocked_record(
        family="admit-profile",
        reason=("this profile cannot declassify; return the untrusted value to "
                "the harness, or reach a granted checked parser"),
        profile=None)


@dataclass(frozen=True)
class AdmissionProfile:
    """How much to trust the AUTHOR of the source being admitted.

    `no_extern`  — forbid new `extern`/host-block declarations in the admitted
                   source (the untrusted author may only compose, not declare
                   host code).
    `granted`    — the allowlist of service names the admitted program may
                   reach. `None` means the allowlist is OFF (unrestricted, the
                   trusted-author default); a set — even the empty set — turns it
                   ON and every externally-reached service must be a member.

    The default `AdmissionProfile()` is inert: no_extern off, allowlist off, so
    a caller that passes no profile compiles exactly as before.

    THE RULE FOR A NEW CALL SITE: source whose AUTHOR is untrusted is admitted
    under `untrusted_author(granted)`, never under a hand-assembled
    `AdmissionProfile(...)` that picks a subset of these fields. Every field is
    a property of the author, so a site that omits one is not a narrower policy,
    it is a door with a hole in it —
    `tests/test_realm_placement_over_the_transport.py` reads the construction
    sites out of the source and holds this.
    """

    no_extern: bool = False
    granted: frozenset[str] | None = None
    # item 249, Slice C: forbid the admitted ROOT source from minting its own
    # declassifiers — no `endorse` in any form, and no root-declared
    # `Trusted`-returning `verified fn`. On by default in `untrusted_author`, so
    # the whole Slice A/B taint discipline cannot be opted out of by the one
    # author item 329 refuses to trust. Off (inert) for a trusted author.
    no_declassify: bool = False
    # item 249, Slice D (D3): derive taint sinks and sources with NO annotation —
    # a shell/exec/terminal-scoped crossing is a sink, a web/net/fs/model/input
    # emission mints its origin. On by default in `untrusted_author` (a
    # model-authored turn annotates nothing), and byte-identical when off, so a
    # plain compile never moves. Also reachable via `revl compile --taint-strict`.
    taint_strict: bool = False
    # item 334 (slice 2): forbid the admitted ROOT source from naming a REALM —
    # `isolate <key> in realm("x")` and the item-162 `realms(...)` route. A realm
    # is not decoration, it is an AUTHORITY ADDRESS: the item-246/251 approval
    # policy scopes its standing approvals and auto-approve rules by
    # `(component glob, realm)` (`session._find_auto_approve`, matched against
    # `ticket["realm"]`, which is `approval.component_realm` -> the component's
    # `isolate` map and `routes` realm sets). An untrusted author writes its own
    # component NAMES, so the glob half is no discriminator at all; the realm is
    # the only one left, and a source that picks its own realm picks which of the
    # operator's standing approvals cover its class-(c) crossings.
    #
    # Off (inert) on a bare `AdmissionProfile()`, so a trusted-author compile is
    # byte-identical; ON in `untrusted_author`, and therefore at EVERY door that
    # admits source whose author is untrusted. It shipped as an opt-in that only
    # `self_extension` set, with `Gate.propose` its one caller, which left the
    # identical one-line grab open at the two doors that built the per-turn
    # profile instead: `mcp.server.AuthoringTrust.profile()` (backing the
    # `revl_load`/`revl_swap` verbs with inline source, and NOT per-turn — a swap
    # replaces the composition and the successor keeps serving) and
    # `mcp.session.Session.admit`. Making the refusal a property of "this author
    # is not trusted" rather than of one call site is what closes the shape
    # instead of the instance.
    no_realm_placement: bool = False
    # issue #1728: the OPERATOR's binding of realm placeholders,
    # `((name, realm), ...)` sorted. `isolate <key> in realm(?<name>)` is the
    # one realm form an untrusted author may write; it names a placeholder, and
    # `realm_placeholders.bind` maps it to the realm bound here, before
    # lowering, or refuses it by name. Empty (the default) binds nothing, so a
    # compile that writes no placeholder is byte-identical. Set only from the
    # operator's side (`--bind-realm`), never from an argument the author sends.
    realm_bindings: tuple = ()

    @property
    def bindings(self) -> dict:
        return dict(self.realm_bindings)

    # issue #1926: the grant made KEY-PRECISE. `None` (every door but one) keeps
    # the allowlist per service name. A set of `(component, requires key)` pairs
    # narrows it: a granted service then covers a requirement only when that
    # exact component and key were granted, so a second component compiled from
    # the same source cannot borrow another component's grant by requiring the
    # same service. Built by `composition._row_profiles` for confined
    # stack-layer rows, whose grant names the keys of one row's component.
    granted_requires: frozenset[tuple[str, str]] | None = None

    @staticmethod
    def untrusted_author(granted, realm_bindings=(),
                         requires=None) -> "AdmissionProfile":
        """THE profile for source whose AUTHOR is not trusted: no new host code,
        reach bounded to an explicit granted service set, no self-minted
        declassifier (item 249 Slice C), derived taint sinks/sources so the
        defense exists with zero annotations (item 249 Slice D), and no
        self-chosen realm (item 334 Slice 2).

        One constructor, not a family of near-misses, because every field is a
        property of the author and nothing about WHICH DOOR the source arrived
        through changes any of them. `no_realm_placement` was the exception —
        opt-in, set only by `self_extension` — and the exception is exactly where
        the hole was: the `revl_load`/`revl_swap` verbs with inline source and
        item 330's per-turn `admit` both built this profile and both let an
        untrusted author write its own authority address."""
        return AdmissionProfile(no_extern=True,
                                granted=frozenset(granted or ()),
                                no_declassify=True,
                                taint_strict=True,
                                no_realm_placement=True,
                                realm_bindings=tuple(realm_bindings or ()),
                                granted_requires=(None if requires is None
                                                  else frozenset(requires)))

    @staticmethod
    def self_extension(granted, realm_bindings=()) -> "AdmissionProfile":
        """The profile a SELF-EXTENDING proposal is admitted under (item 334,
        slice 2) — `Gate.propose`'s door, named for the reader who arrives from
        the proposal loop.

        It is `untrusted_author`, and the realm-placement refusal it was
        introduced to carry now rides in that profile for every untrusted author
        rather than for this one caller. Slice 2 justified the narrow scope by
        saying a `propose` REPLACES the composition while an item-330 per-turn
        `admit` is ADDITIVE and torn down with the turn. Replacement is the wider
        blast radius, and it is still the reason this door was closed first — but
        it is a difference in DURATION, not in authority. `Session._wire_turn`
        rebuilds the class map over the merged composition (it has to; skipping
        it was a total class-(c) bypass), so an additive turn's self-chosen realm
        is the realm on every ticket that turn raises, and one covered crossing
        is all an exfiltration needs. Kept as a distinct name because `propose`'s
        refusal is load-bearing enough to be greppable."""
        return AdmissionProfile.untrusted_author(granted, realm_bindings)

    @property
    def active(self) -> bool:
        return (self.no_extern or self.granted is not None
                or self.no_declassify or self.taint_strict
                or self.no_realm_placement)

    @property
    def untrusted(self) -> bool:
        """Whether the AUTHOR is untrusted — the redaction trigger for navigable
        refusals (item 274). True for the `untrusted_author` profile (which sets
        `no_extern`, a `granted` allowlist, and `no_declassify`); False for a
        trusted author, even one compiling with `--taint-strict` alone, since
        that flag hardens the taint analysis without distrusting the author."""
        return (self.no_extern or self.granted is not None
                or self.no_declassify)


def check_no_extern(root_programs: list[Program], profile: AdmissionProfile) -> None:
    """(a) Refuse if the untrusted-authored source declares any `extern`.

    The check is scoped to the ROOT programs — the source actually being
    admitted — not the imported closure: a pre-granted module the turn `use`s is
    trusted host code that was granted deliberately, but an `extern` written in
    the admitted source itself is exactly the escape hatch this forbids. It is a
    purely structural check on the parsed AST, so it fires BEFORE any host body
    is lowered or run — a compile refusal, per the item.
    """
    if not profile.no_extern:
        return
    for program in root_programs:
        if program.externs:
            decl = program.externs[0]
            has_body = bool(decl.bodies)
            what = (f"host-block extern `{decl.name}` (@"
                    f"{decl.bodies[0].backend} body)" if has_body
                    else f"extern `{decl.name}`")
            raise RevlError(
                program.filename, decl.line,
                f"admission refused: the untrusted-author profile forbids new "
                f"`extern`/host-block declarations, but this source declares "
                f"{what}",
                hint="verbatim host code is unchecked inside the boundary (G8, "
                     "item 24: the gate does not sandbox host code). An untrusted "
                     "author may only COMPOSE pre-granted services, never declare "
                     "its own host code — remove the extern and reach a granted "
                     "service instead",
                code="G8", category="admission",
                plain=_plain("G8", "declare", decl.name),
                navigate=_granted_navigate(profile.granted),
            )


def check_no_asset(root_programs: list[Program], profile: AdmissionProfile) -> None:
    """Refuse an `asset "<path>"` written by an untrusted author (item 459 F1).

    An `asset` is a compile-time FILE READ whose path the admitted source
    chooses. Resolution is jailed to the root compile tree and a file outside it
    is refused, so the reach is bounded — but "which files exist inside the tree
    I am compiled in, and what are their digests" is still an answer the gate
    should not hand an untrusted author for free. The same profile already
    forbids `extern` for the stronger version of that reason, so this rides the
    `no_extern` flag rather than growing a knob.

    Root-scoped and structural, exactly like `check_no_extern`: a pre-granted
    module the turn `use`s is trusted and keeps its assets, and the refusal
    fires on the parsed AST BEFORE any path is resolved or stat'd, so it is
    never itself an existence oracle.
    """
    if not profile.no_extern:
        return
    for program in root_programs:
        for node in getattr(program, "assets", None) or []:
            raise RevlError(
                program.filename, node.line,
                f"admission refused: the untrusted-author profile forbids "
                f"reading host files, but this source names the external "
                f"`asset {node.written!r}`",
                hint="an `asset` resolves and hashes a file from the compile "
                     "tree at build time. An untrusted author may only COMPOSE "
                     "pre-granted services — a frontend asset is contributed by "
                     "the trusted composition that owns the tree (item 459)",
                code="G8", category="admission",
                plain=_plain("G8", "asset", f'asset "{node.written}"'),
                navigate=_granted_navigate(profile.granted),
            )


def _realm_navigate(realms) -> dict:
    """A realm-placement refusal is author-enactable in one direction only: drop
    the clause and run in the shared realm. Naming the realm anyway is an
    OPERATOR alternative (the reviewed, gated swap), never author-enactable —
    which is the whole point of the gate."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, avoids a cycle
    alts = [
        nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=("drop the `in realm(...)` clause and let the component sit "
                    "in the shared realm, which is the only address this "
                    "profile may write"),
            ref="shared-realm"),
        nav.alternative(
            enacts=nav.ENACTS_OPERATOR,
            action=("or have an operator place the component into that realm "
                    "through the reviewed, gated swap — a realm placement is a "
                    "fresh admission, not something an untrusted author "
                    "carries in"),
            ref="operator-swap"),
    ]
    # profile=None on purpose: the admit-profile family does not collapse (§4).
    return nav.record(family="admit-profile",
                      refused={"realms": sorted(set(realms))},
                      blocked=False, alternatives=alts, profile=None)


def _all_placeholders(stmt) -> bool:
    """Whether a `realms(...)` route names no realm, only placeholders the
    operator binds (issue #1728)."""
    held = getattr(stmt, "placeholders", None) or []
    realms = getattr(stmt, "realms", None) or []
    return bool(held) and len(held) == len(realms)


def _iter_realm_placements(node, out: list) -> None:
    """Every realm-naming statement reachable from a parsed AST fragment, by the
    same structural dataclass walk `_iter_var_refs` uses. A recursive walk rather
    than a scan of `ComponentDecl.body`, so a placement nested inside any future
    body-bearing form (a `spawn ... with { ... }` block, say) is seen too — the
    gate must not depend on where in the tree the clause is legal today."""
    from .parser import IsolateStmt, RouteStmt  # noqa: PLC0415 — import cycle
    if isinstance(node, (IsolateStmt, RouteStmt)):
        out.append(node)
        return
    if isinstance(node, (list, tuple)):
        for item in node:
            _iter_realm_placements(item, out)
        return
    fields = getattr(node, "__dict__", None)
    if fields:
        for value in fields.values():
            _iter_realm_placements(value, out)


def check_no_retention_policy(root_programs: list[Program],
                              profile: AdmissionProfile) -> None:
    """Refuse a `retention <name> { ... }` written by an untrusted author (544).

    A retention policy is not a cache setting. `until` is the date past which a
    `Retained[T, P]` value may no longer reach a persistence sink, `hold` is the
    legal-hold exception that OVERRIDES that date, and `deleters` is who may
    demand erasure. All three are authority, and `G-RETAIN` is the guarantee
    over them. A self-evolution loop permitted to "update indexes and retention
    policies" as ordinary behaviour tuning is a loop that can extend its own
    deadline, which is an authority change wearing the clothes of a cache
    setting - which is why `kernel.retention` is on the kernel side of item
    544's boundary and why this refusal exists at the door rather than at a
    later review stage.

    Item 532 measured how subtle the surface already is with no loop touching
    it: the retention refusal was argument-blind across a service seam, so a
    value past its deadline reached a provider's store with the compiler
    silent. A policy an untrusted author wrote for itself is not a surface this
    gate should be reasoning about at all.

    Root-scoped and structural, exactly like `check_no_extern` and
    `check_no_asset`: a pre-granted module the turn `use`s carries the
    OPERATOR'S policies and keeps them, and a `Retained[T, P]` qualifier naming
    one of those stays legal - what the author may not do is mint the policy
    that bounds its own data. It rides the `no_extern` flag rather than growing
    a knob, for the reason `check_no_asset` gives: every field of this profile
    is a property of the author, and a door that picks a subset is a door with
    a hole in it.
    """
    if not profile.no_extern:
        return
    from .kernel_boundary import RETENTION  # noqa: PLC0415 - lazy, avoids a cycle
    for program in root_programs:
        for decl in getattr(program, "retentions", None) or []:
            until = next((v[0] for k, v, _s, _l in decl.fields
                          if k == "until" and v), None)
            deadline = (f" (it declares `until: {until}`)" if until else "")
            raise RevlError(
                program.filename, decl.line,
                f"admission refused: the untrusted-author profile forbids "
                f"declaring a retention policy, but this source declares "
                f"`retention {decl.name}`{deadline} - a retention deadline is "
                f"an authority, not a cache setting, and an author that writes "
                f"its own may extend the date its own data is held to "
                f"(G-RETAIN)",
                hint=f"{RETENTION.why}. A `Retained[T, P]` qualifier naming a "
                     f"policy the trusted composition declares is unaffected: "
                     f"what an untrusted author may not do is mint the policy "
                     f"that bounds its own data. Drop the declaration and name "
                     f"a policy the composition already carries, or have an "
                     f"operator add it (item 520/544, "
                     f"docs/design/545-kernel-boundary-capability.md)",
                code="G-RETAIN", category="admission",
                plain=_plain("G-RETAIN", "retention", f"retention {decl.name}"),
                navigate=_granted_navigate(profile.granted),
            )


def check_no_realm_placement(root_programs: list[Program],
                             profile: AdmissionProfile) -> None:
    """Refuse if the untrusted-authored source names a REALM (item 334, slice 2).

    A realm is an authority address. The item-246/251 approval policy scopes a
    standing approval and an auto-approve rule by `(component glob, realm)`, and
    matches the realm half against `ticket["realm"]`, which is read off the
    crossing component's `isolate` map and `routes` realm sets
    (`approval.component_realm` -> `policy.component_realms` -> the component
    IR's `isolate` and `routes` fields). An
    untrusted author chooses its own component NAMES, so the glob half
    discriminates nothing against it; the realm is the only half left. A source
    that writes `isolate <key> in realm("billing")` therefore selects which of
    the operator's standing approvals cover its class-(c) crossings — it widens
    its own authority, with no fresh admission anywhere in the loop. The item-162
    plural (`realms(...)`, the multi-realm route) is the same fact with a fan-out
    attached and is refused identically.

    Refusing leaves the source in the SHARED realm, which is where a source that
    said nothing was going anyway: it can still be covered by an unscoped rule
    (`realm: None`) or a shared-realm rule, and it can no longer reach into a
    realm-scoped one. The check is strictly narrowing, structural, and root-
    scoped exactly as `check_no_extern` is — a trusted co-composed provider
    module still places whatever the operator wrote.

    "Strictly narrowing" holds for source that was never placed. It does not
    hold for an EDIT of admitted source: deleting the clause from a provider
    that stays admitted names no realm, yet it moves that provider's existing
    provision, and its data, into the shared realm where any shared-realm
    component binds it. This check is syntactic over the incoming text and
    cannot see a deletion, so `check_no_realm_removal` compares the edit
    against the admitted generation (issue #2487).
    """
    if not profile.no_realm_placement:
        return
    from .parser import RouteStmt  # noqa: PLC0415 — import cycle
    for program in root_programs:
        found: list = []
        _iter_realm_placements(program.components, found)
        # issue #1728: `realm(?<name>)` names a placeholder the operator binds,
        # not a realm, so it is not the authority grab this refuses. Nor is a
        # `realms(...)` route whose every entry is one; a route with any
        # literal among its realms names that realm, and is refused.
        found = [stmt for stmt in found
                 if getattr(stmt, "placeholder", None) is None
                 and not _all_placeholders(stmt)]
        if not found:
            continue
        stmt = found[0]
        plural = isinstance(stmt, RouteStmt)
        named = list(stmt.realms) if plural else [stmt.realm]
        spelling = (f'`isolate {stmt.key} in realms('
                    + ", ".join(r if r.startswith("?") else f'"{r}"' for r in named)
                    + ')`') if plural else \
                   f'`isolate {stmt.key} in realm("{stmt.realm}")`'
        raise RevlError(
            program.filename, stmt.line,
            f"admission refused: this profile forbids naming a realm, but this "
            f"source declares {spelling}",
            hint="a realm is an authority address, not decoration — the approval "
                 "policy scopes its standing approvals and auto-approve rules by "
                 "(component glob, realm), and an untrusted author writes its own "
                 "component names, so choosing the realm chooses which standing "
                 "approvals cover its class-(c) crossings. An untrusted author "
                 "may not widen its own authority; drop the clause and run in "
                 "the shared realm, or have an operator place it through the "
                 "gated swap (item 334)",
            # G9: an untrusted author may not MINT authority. `no_declassify`
            # refuses the self-minted declassifier; this refuses the self-minted
            # authority ADDRESS, which is the same rule one layer out — the realm
            # decides which standing approvals cover the crossing.
            code="G9", category="admission",
            plain=_plain("G9", "place", stmt.key),
            navigate=_realm_navigate(
                [r for s in found
                 for r in (list(s.realms) if isinstance(s, RouteStmt)
                           else [s.realm])
                 if not r.startswith("?")]),
        )


def _provisions(ir: dict) -> set[tuple[str, str, str | None]]:
    """`(component, key, realm)` for every provision in `ir`; `None` is the
    shared realm."""
    out = set()
    for comp in ir.get("components") or []:
        placed = comp.get("isolate") or {}
        for key in comp.get("provides") or {}:
            out.add((comp.get("name"), key, placed.get(key)))
    return out


def _removed_provision_realms(admitted: dict,
                              candidate: dict
                              ) -> list[tuple[str, str, str, str | None, str]]:
    """`(component, key, admitted realm, candidate realm, admitted component)`
    for every realm-placed provision the candidate moves out of its realm.

    Compared per `(key, realm)` across every component, not per surviving
    component name (issue #2523): a provider renamed while its clause is
    dropped is a different name holding the same key, and a by-name
    comparison saw no survivor and so nothing moved. The admitted generation
    provides `key` in `realm`; the candidate provides `key` in no component in
    that realm, yet still provides `key` through a provision the admitted
    generation did not have (a new component, or an old one in a new realm).
    That provision is where the key went, and it names the component the
    refusal points at. A key the candidate no longer provides anywhere, or
    provides only through provisions that were already admitted unchanged
    (a second tenant's store), was withdrawn with its provider: nothing
    moved."""
    before = _provisions(admitted)
    after = _provisions(candidate)
    still = {(key, realm) for _c, key, realm in after}
    fresh = sorted(after - before, key=lambda p: (p[0] or "", p[1], p[2] or ""))
    moved = []
    for was, key, realm in sorted(before, key=lambda p: (p[0] or "", p[1],
                                                         p[2] or "")):
        if realm is None or (key, realm) in still:
            continue
        for comp, new_key, now in fresh:
            if new_key == key:
                moved.append((comp, key, realm, now, was))
                break
    return moved


def _key_realms(comp: dict, key: str) -> tuple[str, ...]:
    """Every realm `comp` places `key` in: the `isolate` map's one realm, or
    the item-162 `routes` entry's realm set. An empty tuple is the shared
    realm.

    Lowering writes a `realms(...)` route to its own `routes` field (a route
    targets a required key only), so reading `isolate` alone missed it (issue
    #3121). Both fields are read so a component carrying either form is placed
    exactly where its source says; lowering forbids both on one key, so the
    union is defensive and never double-counts a real placement."""
    realms: list[str] = []
    realm = (comp.get("isolate") or {}).get(key)
    if realm is not None:
        realms.append(realm)
    route = (comp.get("routes") or {}).get(key) or {}
    realms.extend(r for r in route.get("realms") or () if r is not None)
    return tuple(dict.fromkeys(realms))


def _requirements(ir: dict) -> dict[tuple[str, str], tuple[str, ...]]:
    """`(component, key) -> the realms it places the key in` for every key a
    component requires; an empty tuple is the shared realm."""
    out = {}
    for comp in ir.get("components") or []:
        for key in comp.get("requires") or {}:
            out[(comp.get("name"), key)] = _key_realms(comp, key)
    return out


def _removed_requirement_realms(admitted: dict,
                                candidate: dict
                                ) -> list[tuple[str, str, tuple[str, ...],
                                                tuple[str, ...]]]:
    """`(component, key, admitted realms, candidate realms)` for every
    realm-placed requirement the candidate moves out of a realm it was placed
    in (issues #2585, #3121).

    Compared per `(component, key)`: only a component that stays admitted and
    still requires `key` has a placement to lose. A requirer withdrawn takes
    its placement with it, a requirer renamed is a new component, which an
    untrusted author may add in the shared realm like any other, and a
    requirement dropped altogether names no key to bind.

    The admitted placement may be one realm (an `isolate` pin) or several (an
    item-162 `realms(...)` route), and losing ANY of them widens the requirer,
    so the candidate's placement must cover every admitted realm. Dropping the
    route, shrinking it, or replacing it with one realm or the shared realm is
    the same move the singular form already refuses."""
    before = _requirements(admitted)
    after = _requirements(candidate)
    return [(name, key, realms, after[(name, key)])
            for (name, key), realms in sorted(
                before.items(), key=lambda p: (p[0][0] or "", p[0][1]))
            if realms and (name, key) in after
            and not set(realms) <= set(after[(name, key)])]


def _placement_spelling(key: str, realms: tuple[str, ...],
                        routed: bool = False) -> str:
    """The admitted clause a placement came from: the singular `realm(...)`
    pin or the item-162 plural `realms(...)` route. `routed` keeps a
    one-realm route spelled as the route it was."""
    if len(realms) == 1 and not routed:
        return f'isolate {key} in realm("{realms[0]}")'
    return (f'isolate {key} in realms('
            + ", ".join(f'"{realm}"' for realm in realms) + ")")


def _realm_set_spelling(realms: tuple[str, ...], routed: bool = False) -> str:
    """Where a placement now points: the shared realm, one realm, or a route
    across several. `routed` renders a one-realm placement as the `realms(...)`
    clause the candidate wrote, not as the pin it means."""
    if not realms:
        return "the shared realm"
    if len(realms) == 1 and not routed:
        return f'realm("{realms[0]}")'
    return "realms(" + ", ".join(f'"{realm}"' for realm in realms) + ")"


def _component_line(texts: dict | None, filename: str | None, name: str) -> int:
    """The line `component <name>` starts on in the candidate's text for
    `filename`, or 0 when that text is not at hand."""
    text = (texts or {}).get(filename) if filename else None
    if text is None and filename:
        text = (texts or {}).get(os.path.abspath(filename))
    if text is None:
        return 0
    match = re.search(rf"^[ \t]*(?:pub[ \t]+)?component[ \t]+{re.escape(name)}\b",
                      text, re.MULTILINE)
    return text.count("\n", 0, match.start()) + 1 if match else 0


def _realm_sets(ir: dict) -> dict[str, frozenset[str]]:
    """`component -> every realm its placements name`, the set the policy
    selects a component by: read through `policy._entry_realms`, the one
    definition of the placement fields (`isolate` map and item-162 `routes`),
    so this walk and the policy selection cannot drift (issue #3121)."""
    from .policy import _entry_realms  # noqa: PLC0415 — lazy, avoids a cycle
    return {comp.get("name"): _entry_realms(comp)
            for comp in ir.get("components") or []}


def _shrunk_realm_sets(admitted: dict, candidate: dict,
                       former: dict | None = None
                       ) -> list[tuple[str, list[str]]]:
    """`(component, realms it left)` for every component the candidate keeps
    by name that ends with a smaller realm set (issue #2586).

    The per-key walks compare a `(component, key)` pair and exempt one the
    candidate no longer has, so a component that renames the key it is placed
    under, or drops it for a shared-realm key, ends in fewer realms with
    nothing compared. The policy selects a component for realm-scoped rules by
    its whole set, so it has left the rules written for the realms it lost.

    The comparison is against the admitted generation only: whether the
    candidate still places anything else in a lost realm is not asked, since
    an edit can empty the realm in the same step. A component absent from the
    candidate is withdrawn and exempt.

    `former` maps a component the admitted generation no longer holds to the
    realm set it had when last admitted, so withdrawing it in one change and
    adding it back by name outside its realm in the next is compared too: the
    admitted generation alone holds no pair for it, yet a rule written by
    realm selected that name."""
    before = {**(former or {}), **_realm_sets(admitted)}
    after = _realm_sets(candidate)
    return [(name, sorted(before[name] - after[name]))
            for name in sorted(before, key=lambda n: n or "")
            if name in after and not before[name] <= after[name]]


def _refuse_realm_set_shrink(admitted: dict, candidate: dict,
                             texts: dict | None,
                             former: dict | None = None) -> None:
    """Raise the G9 refusal for the first component `_shrunk_realm_sets`
    finds, pointing at it in the candidate's text."""
    shrunk = _shrunk_realm_sets(admitted, candidate, former)
    if not shrunk:
        return
    name, lost = shrunk[0]
    filename = _component_source(candidate, name)
    realms = ", ".join(f'realm("{r}")' for r in lost)
    raise RevlError(
        filename or "<candidate>", _component_line(texts, filename, name),
        f"admission refused: this author cannot shrink the realm set of "
        f"`{name}`: the admitted generation places it in {realms} and the "
        f"candidate does not",
        hint="a realm-scoped allow or deny rule selects a component by every "
             "realm it is placed in, whichever key carries the placement, so "
             "renaming the key or taking a shared-realm key instead moves the "
             "component out of the rules written for that realm. Keep the "
             "placement, withdraw the component, or have an operator move it "
             "through the gated swap (issue #2586)",
        code="G9", category="admission",
        plain=_plain("G9", "unplace", name),
        navigate=_realm_removal_navigate([r for _n, rs in shrunk for r in rs]),
    )


def _component_source(candidate: dict, name: str) -> str | None:
    """The file the candidate's component `name` comes from."""
    return next((c.get("source") for c in candidate.get("components") or []
                 if c.get("name") == name), None)


def check_no_realm_removal(admitted: dict | None, candidate: dict,
                           profile: AdmissionProfile | None,
                           texts: dict | None = None,
                           former: dict | None = None) -> None:
    """Refuse an untrusted edit that moves a surviving provider or requirer out
    of its realm (issues #2487, #2585, #2586), the deletion half of
    `check_no_realm_placement`.

    Writing `isolate <key> in realm("...")` is refused; deleting an admitted
    one names nothing and so passed the syntactic check, while it moves the
    provision, and the data behind it, from a realm-scoped boundary into the
    shared realm, where any shared-realm component may bind it. That is the
    authority widening the placement refusal exists to stop, reached by
    deletion. So a key the admitted generation provides in a realm, and the
    candidate still provides, must still be provided in that realm, whichever
    component provides it now: renaming the provider in the same edit is the
    same move under a new name (issue #2523).

    The same holds for a requirer (issue #2585). Its placement moves no data,
    but the policy counts it: a realm-scoped allow or deny rule selects a
    component by every realm it is isolated into, require keys included. A
    requirer that loses its clause leaves the realm those rules were written
    for, and binds a shared-realm provider of the key when one exists, which
    an untrusted author may add. So a key a surviving component requires in a
    realm must still be required in that realm.

    The item-162 plural `realms(...)` route is the same fact with a fan-out:
    lowering writes it to the component's `routes` field, not its `isolate`
    map, so a walk that read `isolate` alone never compared it (issue #3121).
    Dropping the route, shrinking it or replacing it with one realm left the
    requirer admitted and free to bind a shared-realm provider of the key, so
    a surviving requirer must keep every realm its admitted route named.

    Neither walk sees a component that renames the key it is placed under, or
    drops it for a shared-realm key: the old pair is gone, so nothing is
    compared (issue #2586). The policy selects a component by its whole realm
    set, so a component the candidate keeps by name must not end with fewer
    realms than it had, whichever realm it left and whatever else the
    candidate places there. Route realms are part of that set. That check runs
    last, so the per-key refusals keep their text.

    Withdrawing a component takes its placements with it, which moves nothing
    and is unaffected. So is a trusted author (`None` profile) and a first
    generation (`admitted is None`).

    `texts` maps each candidate filename to its text, so the refusal points at
    the line the component starts on."""
    if profile is None or not profile.no_realm_placement or not admitted:
        return
    moved = _removed_provision_realms(admitted, candidate)
    required = _removed_requirement_realms(admitted, candidate)
    if not moved and not required:
        _refuse_realm_set_shrink(admitted, candidate, texts, former)
        return
    lost: list[str] = []
    if moved:
        name, key, realm, now, was = moved[0]
        spelling = f'isolate {key} in realm("{realm}")'
        where = "the shared realm" if now is None else f'realm("{now}")'
        lost.extend(m[2] for m in moved)
        what = "provision"
    else:
        name, key, admitted_realms, now_realms = required[0]
        was, what = name, "requirement"
        admitted_comp = next((c for c in admitted.get("components") or []
                              if c.get("name") == name), {})
        candidate_comp = next((c for c in candidate.get("components") or []
                               if c.get("name") == name), {})
        spelling = _placement_spelling(
            key, admitted_realms,
            routed=key in (admitted_comp.get("routes") or {}))
        where = _realm_set_spelling(
            now_realms, routed=key in (candidate_comp.get("routes") or {}))
    # a mixed edit can move a provision AND drop a route: the navigable
    # refusal names every realm either half left (issue #3121).
    lost.extend(r for _n, _k, realms, now in required
                for r in realms if r not in set(now))
    origin = "" if was == name else f" on `{was}`"
    filename = _component_source(candidate, name)
    raise RevlError(
        filename or "<candidate>", _component_line(texts, filename, name),
        f"admission refused: this author cannot remove the realm placement of "
        f"`{name}`: the admitted `{spelling}`{origin} "
        f"would move its `{key}` {what} to {where}",
        hint="removing a realm clause from a provider that stays admitted, "
             "or from one renamed in the same edit, makes "
             "its provision, and the data behind it, bindable by any "
             "shared-realm component, which widens authority as surely as "
             "naming a realm does. Removing it from a requirer takes the "
             "component out of the realm the operator's realm-scoped rules "
             "select it by, and a `realms(...)` route that is dropped, shrunk "
             "or narrowed to one realm leaves every realm it no longer names "
             "the same way. Keep the clause, withdraw the component "
             "instead, or have an operator move it through the gated swap "
             "(issues #2487, #2523, #2585, #3121)",
        code="G9", category="admission",
        plain=_plain("G9", "unplace", name),
        navigate=_realm_removal_navigate(lost),
    )


def _realm_removal_navigate(realms) -> dict:
    """The removal refusal's alternatives: the author may keep the placement
    or withdraw the whole component; moving it is the operator's."""
    from . import navigate as nav  # noqa: PLC0415 - lazy, avoids a cycle
    alts = [
        nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=("keep the admitted `in realm(...)` or `in realms(...)` "
                    "clause on the component, or withdraw the component, "
                    "which takes its placement with it"),
            ref="keep-realm"),
        nav.alternative(
            enacts=nav.ENACTS_OPERATOR,
            action=("or have an operator move the placement through the "
                    "reviewed, gated swap"),
            ref="operator-swap"),
    ]
    return nav.record(family="admit-profile",
                      refused={"realms": sorted(set(realms))},
                      blocked=False, alternatives=alts, profile=None)


def _iter_var_refs(node, out: set) -> None:
    """Collect every bare-name reference (`ExprVar.name`) reachable from a parsed
    AST fragment, by the same structural dataclass walk as `_iter_endorse`. A
    named-imported extern is in a body's scope only as a bare callable (an
    alias-qualified `mod.sh(...)` is rejected by lower — externs are not reachable
    through a module alias), so a bare-name sweep of the root bodies is exactly
    the reach surface. Structural, so it runs on the parsed source before any host
    body could be lowered or run."""
    from .parser import ExprVar  # noqa: PLC0415 — lazy, avoids import cycle
    if isinstance(node, ExprVar):
        out.add(node.name)
    if isinstance(node, (list, tuple)):
        for item in node:
            _iter_var_refs(item, out)
        return
    fields = getattr(node, "__dict__", None)
    if fields:
        for value in fields.values():
            _iter_var_refs(value, out)


def check_no_host_extern_reach(root_programs: list[Program],
                               merged_fn_decls: list,
                               host_externs: dict,
                               profile: AdmissionProfile) -> None:
    """(a2) Refuse if an untrusted-authored turn REACHES an extern that carries a
    host body: the import-and-call bypass of `check_no_extern`, closed across the
    WHOLE transitive module closure (items 330 and 329/transitive).

    `check_no_extern` refuses a root that DECLARES an extern, but nothing stopped
    a root from `use "stdlib/shell.rvl" { sh }` and calling `sh(...)`: the extern
    is DECLARED in a search-path module (trusted host code, granted deliberately)
    yet REACHED from the untrusted turn. That runs arbitrary host code under the
    profile whose whole purpose is to forbid it. The design's intent is "compose
    granted SERVICES, never reach host code"; a host-body extern is host code just
    the same (item 24: the gate does not sandbox host code).

    The 330 cut walked only the ROOT's directly-imported extern surface and swept
    only the ROOT bodies. But `compile_files` MERGES and LOWERS the entire
    transitive `included` closure into one program, so an untrusted turn reaches
    arbitrary host code through a `pub fn` wrapper in a NON-root module: the wrapper
    is bare-callable from a root body and its own body reaches the host extern. The
    reach is real (the merged doc lowers and carries the host body) but was neither
    SEEN by the root-`uses`-only feeder nor SWEPT by the root-only reference sweep.

    So the feeder (`_included_host_externs`) now keys every host-body extern in ANY
    included module by name, and this sweep is a transitive call-graph reachability
    pass: starting from every root component / provide-method body and every root
    fn body (the admitted source), it follows bare-name calls into imported `pub
    fn`s across `merged_fn_decls` and refuses the moment any reached name is a
    host-body extern. This is the PRECISE call graph, not a closure over-
    approximation: an included module whose host extern is never actually reached
    from a root does NOT false-refuse (matching `test_untrusted_importing_a_pure_fn`
    additivity). Refusal is otherwise conservative and sound: ANY bare reference
    to a host-body extern anywhere on a reachable path is a reach and is refused,
    full stop, with no extern allowlist and across all classifications, exactly
    `check_no_extern`'s stance. It fires at COMPILE (admission), before any host
    body runs, and names the reached extern, the module it came from, and the rule.
    """
    if not profile.no_extern or not host_externs:
        return
    host_names = set(host_externs)
    fn_by_name: dict = {}
    for fn in merged_fn_decls:
        # first binding wins; the merge already refused a genuine pub-name
        # duplicate, and privates are mangled apart, so a name maps to one body.
        fn_by_name.setdefault(fn.name, fn)

    for program in root_programs:
        # seed the reach set from the admitted source: every bare name referenced
        # from a root component / provide body and from a root fn body.
        reached_names: set = set()
        _iter_var_refs(program.components, reached_names)
        _iter_var_refs(program.fn_decls, reached_names)
        # transitively follow bare-name calls into imported `pub fn` bodies across
        # the merged closure; a fn body's bare refs join the reach set.
        worklist = [n for n in reached_names if n in fn_by_name]
        visited_fns: set = set()
        while worklist:
            fn_name = worklist.pop()
            if fn_name in visited_fns:
                continue
            visited_fns.add(fn_name)
            body_refs: set = set()
            _iter_var_refs(fn_by_name[fn_name], body_refs)
            for ref in body_refs:
                if ref not in reached_names:
                    reached_names.add(ref)
                    if ref in fn_by_name:
                        worklist.append(ref)

        reached_host = reached_names & host_names
        if not reached_host:
            continue
        name = sorted(reached_host)[0]
        decl, module_path = host_externs[name]
        backend = decl.bodies[0].backend if decl.bodies else "?"
        raise RevlError(
            program.filename, decl.line,
            f"admission refused: the untrusted-author profile forbids reaching "
            f"host code, but this source transitively reaches host-block extern "
            f"`{name}` ({decl.classification} @{backend} body, from "
            f"`{module_path}`): a host-body `extern`, reached through the merged "
            f"module closure, is verbatim host code the gate does not sandbox "
            f"(G8, item 24)",
            hint="`no_extern` forbids DECLARING host code; REACHING a host extern "
                 "is the same escape hatch by another door: directly, or through "
                 "a `pub fn` wrapper in an imported module the merge lowers into "
                 "the same program. An untrusted author may only COMPOSE pre-"
                 "granted services, never reach a host extern; drop the import "
                 "and reach a granted service instead (items 330, 329/transitive)",
            code="G8", category="admission",
            plain=_plain("G8", "reach", name),
            navigate=_granted_navigate(profile.granted, reached=name),
        )


def _iter_endorse(node, out: list) -> None:
    """Collect every `ExprEndorse` node reachable from a parsed AST fragment, by
    a structural walk over dataclass fields and containers. Structural (like
    `check_no_extern`) so it fires on the parsed source, before lowering."""
    from .parser import ExprEndorse  # noqa: PLC0415 — lazy, avoids import cycle
    if isinstance(node, ExprEndorse):
        out.append(node)
    if isinstance(node, (list, tuple)):
        for item in node:
            _iter_endorse(item, out)
        return
    fields = getattr(node, "__dict__", None)
    if fields:
        for value in fields.values():
            _iter_endorse(value, out)


def check_no_declassify(root_programs: list[Program],
                        profile: AdmissionProfile) -> None:
    """(c) Refuse if the untrusted-authored source mints its own declassifier
    (item 249, Slice C, closing hole 2 for the untrusted author).

    Two doors, both refused structurally on the parsed ROOT AST, before lowering
    (like `no_extern`): an `endorse` in any form, and a `verified fn` whose
    return mentions `Trusted[...]`. Declassification for an admitted turn then
    comes only from the pre-granted closure (a granted checked parser) or a human
    approval — never from the turn's own source. Refused loudly, so the model
    gets the repair signal rather than a mystery G9 downstream."""
    if not profile.no_declassify:
        return
    from .taint import _mentions_trusted  # noqa: PLC0415 — lazy, avoids cycle
    for program in root_programs:
        # door 1: a self-declared laundering `verified fn`.
        for fn in program.fn_decls:
            if getattr(fn, "verified", False) and _mentions_trusted(fn.returns):
                raise RevlError(
                    program.filename, fn.line,
                    f"admission refused: the untrusted-author profile forbids "
                    f"self-minted declassifiers, but `verified fn {fn.name}` "
                    f"returns `Trusted[...]` — a laundering parser the turn "
                    f"declares itself",
                    hint="`verified` proves totality, not validation quality; an "
                         "untrusted author may not mint its own declassifier. "
                         "Reach a granted checked parser, or gate the downgrade on "
                         "a human approval (item 249, Slice C)",
                    code="G9", category="admission",
                    plain=_plain("G9", "trust_fn", f"verified fn {fn.name}"),
                    navigate=_no_declassify_navigate())
        # door 2: an `endorse` anywhere in the admitted source.
        endorses: list = []
        _iter_endorse(program.fn_decls, endorses)
        _iter_endorse(program.components, endorses)
        if endorses:
            first = endorses[0]
            raise RevlError(
                program.filename, getattr(first, "line", 0),
                f"admission refused: the untrusted-author profile forbids "
                f"declassification, but this source calls `endorse[{first.origin}]"
                f"(...)` — an untrusted author may not downgrade taint",
                hint="declassification for an admitted turn comes only from the "
                     "pre-granted closure (a granted checked parser) or a human "
                     "approval, never from the turn's own `endorse` (item 249, "
                     "Slice C)",
                code="G9", category="admission",
                plain=_plain("G9", "endorse", f"endorse[{first.origin}]"),
                navigate=_no_declassify_navigate())


# The realm a key with no `isolate` clause lives in. Mirrors `lower.SHARED_REALM`
# (kept local so the allowlist check has no import-time dependency on lower).
_SHARED_REALM = ""


def _manifest_entries(document: dict) -> list | None:
    """The lowered manifest's component entries — the WHOLE resulting composition
    (the admitted candidate's components PLUS every ambient component still
    running), each with its bare `provides` key list and its `isolate`/`routes`
    realm bindings. `None` when the document carries no usable manifest, which
    the caller must treat as INDETERMINATE (fail closed), never as "no ambient
    provider exists"."""
    manifest = document.get("manifest")
    if not isinstance(manifest, dict):
        return None
    entries = manifest.get("components")
    if not isinstance(entries, list):
        return None
    return entries


def _provider_of(entries: list) -> dict:
    """`(key, realm) -> providing component name`, resolved exactly as `lower`'s
    link phase resolves it: provision disjointness is per-`(key, realm)` and, on
    a G2 conflict, the FIRST provider stays registered (lower keeps it so route
    and edge resolution still find a provider rather than fabricating a "no
    provider"). Mirroring that here means the allowlist reasons about the SAME
    binding the wiring will perform."""
    table: dict = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        isolate = entry.get("isolate") or {}
        for key in entry.get("provides") or ():
            realm = isolate.get(key, _SHARED_REALM) if isinstance(isolate, dict) \
                else _SHARED_REALM
            table.setdefault((key, realm), entry.get("name"))
    return table


def _binding_targets(entries: list, provider_of: dict, comp_name: str,
                     key: str) -> set | None:
    """The component name(s) a `requires <key>` on `comp_name` actually BINDS to
    in the resulting composition, or `None` when that cannot be determined.

    This is the whole point of the check: the wiring resolves a requirement by
    provision KEY (per realm), never by service NAME. A routed key (`isolate
    <key> in realms(...)`) binds one provider per named realm, so every leg is a
    target; a plain key binds the single provider of `(key, realm)`.

    `None` (indeterminate) is returned when the requiring component has no
    manifest entry (a spawn TEMPLATE is instantiated at runtime and takes no
    place in the static table), when no provider owns the key, or when a routed
    leg dangles. The caller fails closed on `None`.
    """
    entry = None
    for candidate in entries:
        if isinstance(candidate, dict) and candidate.get("name") == comp_name:
            entry = candidate
            break
    if entry is None:
        return None
    routes = entry.get("routes") or {}
    if isinstance(routes, dict) and key in routes:
        route = routes.get(key) or {}
        realms = route.get("realms") or ()
        if not realms:
            return None
        targets: set = set()
        for realm in realms:
            provider = provider_of.get((key, realm))
            if provider is None:
                return None
            targets.add(provider)
        return targets
    isolate = entry.get("isolate") or {}
    realm = isolate.get(key, _SHARED_REALM) if isinstance(isolate, dict) \
        else _SHARED_REALM
    provider = provider_of.get((key, realm))
    if provider is None:
        return None
    return {provider}


def check_allowlist(document: dict, profile: AdmissionProfile) -> None:
    """(b) Refuse if the admitted program reaches a service outside `granted`.

    A component "reaches" a service by `requires`-ing it. Every required service
    must be in the granted allowlist, with ONE exemption: a requirement that
    binds to the candidate's OWN provision is internal wiring, not an outward
    reach.

    That exemption used to be keyed on the service NAME — "does any component of
    this turn provide a service of this name?" — while the wiring binds by
    provision KEY. The gap was a full bypass of the allowlist: a candidate
    declared one throwaway component providing the same SERVICE under an unused
    KEY, which made the service count as "internal", and its real
    `requires <live-key>: <Service>` was then never checked at all — at wiring
    time it bound to the ambient, host-backed provider that owns that key. The
    `granted` argument became decorative, and the same trick reached the admit
    decider itself past item 334's FORBIDDEN_GRANT rule (which only inspects the
    granted set, and the bypass never has to NAME the decider).

    So the exemption is now resolved the way the wiring resolves: find which
    provision key/realm the requirement BINDS to, and exempt it only when every
    binding target is one of the candidate's OWN components AND that component
    provides that key with the same service. A binding onto an AMBIENT provider
    is an outward reach and must be granted, no matter what the turn also
    provides under other keys.

    Fails CLOSED: if the binding target cannot be determined (no manifest, a
    requiring component that takes no place in the static table, no provider of
    the key, a dangling routed leg), the requirement is NOT exempt and must be
    granted like any other reach.
    """
    if profile.granted is None:
        return
    granted = profile.granted
    granted_requires = profile.granted_requires
    components = document.get("components") or []
    # the candidate's OWN components: `document["components"]` is only what this
    # compile produced (the admitted source), never the ambient composition.
    own_provisions: dict = {}
    for comp in components:
        provides = comp.get("provides")
        own_provisions[comp.get("name")] = dict(provides) \
            if isinstance(provides, dict) else {}
    entries = _manifest_entries(document)
    provider_of = _provider_of(entries) if entries is not None else {}

    def _own_binding(comp_name: str, key: str, service: str) -> bool:
        """Whether `requires key: service` on `comp_name` binds ONLY to the
        candidate's own provision(s) of that key."""
        if entries is None:
            return False           # indeterminate -> not exempt (fail closed)
        targets = _binding_targets(entries, provider_of, comp_name, key)
        if not targets:
            return False           # indeterminate / unbound -> not exempt
        for target in targets:
            if target not in own_provisions:
                return False       # binds to an AMBIENT provider: an outward reach
            if own_provisions[target].get(key) != service:
                return False       # own provision, but of a different service
        return True

    for comp in components:
        requires = comp.get("requires") or {}
        name = comp.get("name")
        for key, service in requires.items():
            if service in granted and (granted_requires is None
                                       or (name, key) in granted_requires):
                continue
            if _own_binding(name, key, service):
                continue
            if service in granted:
                _refuse_ungranted_key(document, comp, key, service, granted_requires)
            allowed = ", ".join(f"`{s}`" for s in sorted(granted)) or "<nothing>"
            # the decoy shape, named explicitly so the repair signal is not a
            # mystery: the turn DOES provide this service, just not under the key
            # the requirement binds to.
            decoy_keys = sorted(
                k for prov in own_provisions.values()
                for k, svc in prov.items() if svc == service and k != key)
            if decoy_keys:
                where = ", ".join(f"`{k}`" for k in decoy_keys)
                extra = (f" This turn does provide `{service}` under key(s) "
                         f"{where}, but a `requires` binds by KEY, not by service "
                         f"name: `{key}` binds elsewhere (an ambient provider, or "
                         f"nothing at all), so that provision does not make the "
                         f"reach internal.")
            else:
                extra = ""
            raise RevlError(
                comp.get("source") or document.get("filename") or "<candidate>",
                0,
                f"admission refused: component `{name}` reaches "
                f"service `{service}` {_reach_clause(document, service, key)}, "
                f"which is not in the granted set",
                hint=f"the untrusted-author profile grants [{allowed}] and "
                     f"nothing else; an admitted turn may only reach a granted "
                     f"service or one its OWN components provide under the very "
                     f"key it requires (item 329 allowlist).{extra}",
                code="R2", category="admission",
                plain=_plain("R2", "ungranted", service),
                navigate=_granted_navigate(granted, reached=service),
            )


def _refuse_ungranted_key(document: dict, comp: dict, key: str, service: str,
                          granted_requires: frozenset) -> None:
    """The key-precise half of the allowlist (issue #1926): `service` is
    granted, but to another component's key, not to this requirement."""
    name = comp.get("name")
    holders = sorted(f"`{c}.{k}`" for c, k in granted_requires
                     if _comp_service_of(document, c, k) == service)
    raise RevlError(
        comp.get("source") or document.get("filename") or "<candidate>",
        0,
        f"admission refused: component `{name}` reaches service `{service}` "
        f"{_reach_clause(document, service, key)}, and no grant names "
        f"`{name}.{key}`",
        hint=(f"`{service}` is granted only to {', '.join(holders) or 'another component'}. "
              f"A grant is key-precise: it covers the granted row's own "
              f"component under the keys it names, never another component "
              f"compiled from the same source. Grant this component's row, or "
              f"provide `{key}` inside the turn."),
        code="R2", category="admission",
        plain=_plain("R2", "ungranted_key", service),
    )


def _emission_tokens(document: dict, service: str) -> tuple[tuple[str, ...], bool]:
    """The capability tokens `service` declares on its emission methods
    (`emission[jobs] fn start(...)`), sorted and deduplicated, and whether it
    also has an unbounded `emission fn` (issue #3586). Empty and False when
    the document carries no such declaration."""
    spec = (document.get("services") or {}).get(service)
    methods = spec.get("methods") if isinstance(spec, dict) else None
    tokens: set[str] = set()
    unbounded = False
    for mspec in (methods or {}).values():
        if not (isinstance(mspec, dict) and mspec.get("emission")):
            continue
        caps = mspec.get("capabilities")
        if caps:
            tokens.update(str(t) for t in caps)
        else:
            unbounded = True
    return tuple(sorted(tokens)), unbounded


def _reach_clause(document: dict, service: str, key: str) -> str:
    """How a refusal says the service was reached: the binding key is a local
    name, so name the capability tokens too when the service declares any.
    A service with no tokens keeps the plain `(via ...)` text."""
    tokens, unbounded = _emission_tokens(document, service)
    if not tokens:
        return f"(via `requires {key}`)"
    listed = ", ".join(tokens)
    if unbounded:
        listed += ", and an unbounded emission"
    return f"(emission tokens: {listed}) via `requires {key}`"


def _comp_service_of(document: dict, comp_name: str, key: str):
    """The service `comp_name` requires under `key` in `document`, or None."""
    for comp in document.get("components") or []:
        if comp.get("name") == comp_name:
            return (comp.get("requires") or {}).get(key)
    return None


def enforce_source(root_programs: list[Program],
                   profile: AdmissionProfile | None) -> None:
    """Pre-lowering half of the profile: the structural checks on the parsed
    source (no new extern, no self-minted declassifier, no self-chosen realm).
    Runs BEFORE lowering, so an untrusted `extern` is refused with the profile's
    own message before any host body is even lowered — never a runtime check. A
    `None`/inert profile is a no-op."""
    if profile is None:
        return
    if profile.no_extern:
        check_no_extern(root_programs, profile)
        check_no_asset(root_programs, profile)  # item 459 F1
        check_no_retention_policy(root_programs, profile)  # item 544
    if profile.no_declassify:
        check_no_declassify(root_programs, profile)
    # item 334 slice 2: the realm-placement refusal, root-scoped exactly as the
    # no-extern check is (a trusted co-composed provider module still places
    # whatever the operator wrote) and structural exactly as it is (no lowering,
    # no runtime). Inert unless `no_realm_placement` is set, which only
    # `self_extension` does — item 330's per-turn admit is byte-identical.
    if profile.no_realm_placement:
        check_no_realm_placement(root_programs, profile)


def _entry_realm(entry: dict, key: str) -> str:
    isolate = entry.get("isolate") or {}
    return isolate.get(key, _SHARED_REALM) if isinstance(isolate, dict) \
        else _SHARED_REALM


def _string_leaves(node, out: set) -> None:
    if isinstance(node, str):
        out.add(node)
    elif isinstance(node, dict):
        for value in node.values():
            _string_leaves(value, out)
    elif isinstance(node, list):
        for value in node:
            _string_leaves(value, out)


def _declarations(document: dict) -> dict:
    """Every component, `fn` and extern of `document`, by name. A name can be
    held by more than one kind, so each name maps to all of them."""
    functions = document.get("functions") or []
    if isinstance(functions, dict):
        functions = list(functions.values())
    decls: dict = {}
    for kind, group in (("fn", functions),
                        ("component", document.get("components") or []),
                        ("extern", document.get("externs") or [])):
        for decl in group:
            if isinstance(decl, dict) and isinstance(decl.get("name"), str):
                decls.setdefault(decl["name"], []).append((kind, decl))
    return decls


def _referenced(document: dict, name: str, decls: dict | None = None) -> set:
    """`name` plus every component, function and extern of `document` its
    declaration names, transitively: a helper `fn` it calls, a template it
    spawns, and whatever those name in turn. Read off every string in the
    lowered declaration, so it can only name too much, which here refuses too
    much."""
    if decls is None:
        decls = _declarations(document)
    seen: set = set()
    todo = [name]
    while todo:
        current = todo.pop()
        if current in seen or current not in decls:
            continue
        seen.add(current)
        leaves: set = set()
        _string_leaves([decl for _kind, decl in decls[current]], leaves)
        todo.extend(leaf for leaf in leaves if leaf in decls and leaf not in seen)
    return seen


#: where a declaration was written, not what it is: an edit elsewhere in the
#: file moves these and changes nothing the declaration resolves to
_POSITION_KEYS = frozenset({"line", "col", "column", "end_line", "end_col",
                            "span", "source", "file", "pos", "loc"})


def _without_positions(node):
    if isinstance(node, dict):
        return {key: _without_positions(value) for key, value in node.items()
                if key not in _POSITION_KEYS}
    if isinstance(node, list):
        return [_without_positions(value) for value in node]
    return node


def _resolved_closure(document: dict, name: str) -> str | None:
    """What the component `name` resolves to in `document`: its own lowered
    declaration and that of every `fn`, component and extern it reaches,
    host bodies included, with source positions left out. Two documents in
    which a component's text is identical can still differ here: a name it
    calls is bound to another declaration by a `use`, or the declaration under
    that name was rewritten. `None` when the document does not carry the
    component's body."""
    import json  # noqa: PLC0415
    decls = _declarations(document)
    if not any(kind == "component" and "body" in decl
               for kind, decl in decls.get(name, ())):
        return None
    closure = sorted(_referenced(document, name, decls))
    return json.dumps(
        [[other, kind, _without_positions(decl)]
         for other in closure for kind, decl in decls[other]],
        sort_keys=True, default=str)


def _runs_host_code(running: dict, name: str, surfaces: dict) -> bool:
    """Whether the running component `name` reaches host code, itself or
    through a component it names (a spawned template), read off the running
    document's own G8 boundary surface (computed once per check, into
    `surfaces`). Fails CLOSED: a running document that does not carry the
    component's body (a bare manifest projection) cannot show that it reaches
    none, so the answer is yes."""
    from .boundary import _boundary  # noqa: PLC0415 - lazy, off the hot path
    if not any(isinstance(comp, dict) and comp.get("name") == name
               and "body" in comp for comp in running.get("components") or []):
        return True
    if "report" not in surfaces:
        try:
            surfaces["report"] = _boundary(running)
        except Exception:  # noqa: BLE001 - an unreadable surface is not "no host code"
            surfaces["report"] = None
    report = surfaces["report"]
    if report is None or name not in report:
        return True
    return any(report[other].get("externs")
               for other in _referenced(running, name) if other in report)


def check_running_owner(document: dict, withdrawn: list, running: dict,
                        owners: dict, if_authored: dict | None = None) -> None:
    """Refuse a candidate whose author is not trusted when it takes the place
    of a running provider that is not the author's to replace.

    A candidate component whose name matches a running one replaces it, and
    `replacing=` withdraws further running components in the same admission.
    Either way the candidate's own provision of a key then stands where the
    running provider stood, and `check_allowlist` reads a requirement bound to
    it as the candidate's internal wiring. Whether the author may stand there
    is decided here, against the RUNNING owner of the key:

      - an author who may declare no host code (`no_extern`) may not replace a
        running provider that reaches host code;
      - an author bounded by a granted allowlist (`granted` is a set) composes
        the running providers and replaces none of them.

    `owners` maps each candidate component to the profile of the author who
    wrote it (`None` for a trusted author or the operator's own unchanged
    text), so a trusted replacement by name is untouched. `withdrawn` is the
    manifest entries this admission takes out of the running composition. The
    refusal is the one the per-turn admit door gives: G2, kind `replace`.

    Under the diff rule a component can be the operator's unchanged text and
    still run something else: a `fn` it calls or a template it spawns was
    rewritten, or a name it calls is bound to another declaration by a `use`.
    `if_authored` gives, for such a component, the profile it would carry had
    the author written it. It is decided under that profile unless everything
    it resolves to is the same in the running and the candidate documents
    (`_resolved_closure`), compared by declaration and not by name.
    """
    taken = {entry.get("name"): entry for entry in withdrawn or ()
             if isinstance(entry, dict) and entry.get("provides")}
    if not taken:
        return
    clash: dict = {}
    surfaces: dict = {}
    for comp in document.get("components") or []:
        name = comp.get("name")
        profile = owners.get(name)
        if profile is None and if_authored and name in taken:
            wider = if_authored.get(name)
            if wider is not None and (
                    wider.granted is not None
                    or (wider.no_extern
                        and _runs_host_code(running, name, surfaces))):
                before = _resolved_closure(running, name)
                if before is None or before != _resolved_closure(document, name):
                    profile = wider
        if profile is None or not (profile.no_extern
                                   or profile.granted is not None):
            continue
        hits = [name] if name in taken else []
        for key in comp.get("provides") or ():
            realm = _entry_realm(comp, key)
            hits += [other for other, entry in taken.items()
                     if other != name and key in entry["provides"]
                     and _entry_realm(entry, key) == realm]
        for hit in hits:
            if profile.granted is not None \
                    or _runs_host_code(running, hit, surfaces):
                clash.setdefault(hit, comp)
    if not clash:
        return
    names = sorted(clash)
    comp = clash[names[0]]
    raise RevlError(
        comp.get("source") or document.get("filename") or "<candidate>", 0,
        f"admission refused: the candidate would replace running "
        f"component(s) {', '.join(names)}, whose provision is not this "
        f"author's to replace",
        hint="source admitted under the untrusted-author profile composes the "
             "running providers; it does not take the place of one that "
             "reaches host code, or of any provider when a granted set bounds "
             "the author. Declare the component under a new name and a new "
             "key, or have the operator make the replacement.",
        code="G2", category="admission",
        plain=_plain("G2", "replace", names[0]))


def enforce_document(document: dict, profile: AdmissionProfile | None) -> None:
    """Post-lowering half of the profile: the granted-allowlist check on the
    lowered document (it needs the resolved `requires`/`provides`). A
    `None`/inert profile is a no-op, so a trusted-author compile is
    byte-identical."""
    if profile is None or profile.granted is None:
        return
    check_allowlist(document, profile)


def enforce_document_per_root(document: dict,
                              owners: dict) -> None:
    """The granted-allowlist half, PER ROOT (roadmap item 426 S4).

    `owners` maps each admitted component's name to `(root, profile)`: the
    canonical source ROOT that declared it (an opaque, hashable owner key — the
    compiler passes the root module's abspath) and that root's admission
    profile. A component whose owner profile has no granted allowlist (`None` —
    first-party / unrestricted) is not checked; every other component's reaches
    are bounded by ITS OWN root's granted set.

    Components are grouped by owning ROOT — NOT by the profile object — so the
    internal-wiring exemption (`check_allowlist`'s "binds to the candidate's OWN
    provision") counts only the sibling components declared by the SAME root as
    "own": a row reaching a service that a DIFFERENT root provides is an outward
    reach and must be granted, even when the two roots share one immutable
    `AdmissionProfile` object (#643 — keying on `id(profile)` merged such roots
    into one bucket and leaked one root's provision into another's exemption
    scope; the decision must not depend on Python object reuse). The `manifest`
    in the document view is left whole, so binding-target resolution still sees
    the entire resulting composition — only the set of components being checked,
    and the set counted as "own", is narrowed to the root. Grouping by root
    (rather than one call per component) keeps a turn that legitimately splits
    into several own components under one root inside one exemption scope,
    matching the pre-split whole-turn semantics for a uniform root."""
    if not owners:
        return
    # group component names by owning ROOT, preserving the components' order in
    # the document so refusals are deterministic. Each root maps to exactly one
    # profile, so the bucket carries that root's profile alongside its rows.
    by_root: dict[object, tuple[AdmissionProfile, list]] = {}
    components = document.get("components") or []
    for comp in components:
        owner = owners.get(comp.get("name"))
        if owner is None:
            continue
        root, profile = owner
        if profile is None or profile.granted is None:
            continue
        bucket = by_root.setdefault(root, (profile, []))
        bucket[1].append(comp)
    for profile, comps in by_root.values():
        view = dict(document)
        view["components"] = comps
        check_allowlist(view, profile)

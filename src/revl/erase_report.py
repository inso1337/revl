"""`revl erase-report --realm <r>` — right-to-erasure evidence from the type
system (roadmap item 29).

Nobody generates erasure evidence from a compiler today. Every ingredient
already exists in this toolchain and works on its own; this module is a
*report generator* that composes three of them into one auditor-facing
artifact scoped to a single realm:

  1. IN-PROCESS STATE GONE — the runtime no-residue proof (R4). Booting the
     composition on the cordis runtime and tearing it down proves the
     registry, provisions, effect disposables and event listeners all return
     to baseline (`revl.mcp.session.Session.unload`). The realm's components
     are part of that teardown, and the provisions they held (enumerated
     statically) are the in-process state the proof erases.

  2. BOUNDARY CROSSINGS, COMPENSATED vs BARE — every emission call site and
     reached host extern the realm's components make, read from the G8
     boundary surface (`revl.query.Composition`), each tagged as compensated
     (a `compensate` clause is attached) or bare (nothing was done about it).
     A computer-use crossing is tagged with one of item 522's five residue
     states instead, because `bare` covers three outcomes there and two of the
     three readings are false for it.

  3. OTHER REALMS PROVABLY UNTOUCHED — the withdrawal cascade (`revl.query.
     withdrawal`, EXACT precision) of the realm's components. G2 makes each
     `(key, realm)` provision unique, so tearing down realm `r` cannot orphan
     a consumer in another realm; the `survivors` set is the proof, and this
     report checks that every component outside the realm is a survivor.

HONEST SCOPE (paper §6.1, compensation is NOT inversion). The report states
its own scope in its header. A `compensate` clause is a second boundary
crossing chosen to offset the first; it does not un-issue the first. Anything
downstream that already observed a crossing — a replica, a trigger, a webhook,
a human — has already observed it. This report ENUMERATES that exposure so an
auditor can see exactly what left the system and whether anything was done
about it. It does NOT, and cannot, undo it. The state-gone proof is about
in-process runtime state only; it says nothing about data that already
crossed the boundary.

This module is READ-ONLY on the machinery it composes: it consumes the
outputs of `query`, `audit_diff` and `session` and adds only the realm-scoped
composition and its rendering. It reuses `interchange`'s versioned-document
discipline for the `--json` form.
"""

from __future__ import annotations

from . import ui_transaction as uitx
from .lower import SHARED_REALM
from .query import Composition, classify_compensation, withdrawal

# Report identity — a versioned, self-describing artifact, in the spirit of
# `interchange.stamp`. Bump MINOR for an additive change, MAJOR for a breaking
# one (a removed or re-shaped member).
ERASE_REPORT_VERSION = "1.1"
ERASE_REPORT_KIND = "revl.erase-report"

# The header the report states about itself. This is load-bearing prose: it is
# the difference between "we deleted the data" (false) and "we can prove the
# in-process state is gone and here is exactly what already left the system"
# (what this artifact actually establishes).
#: What an auditor must do about one computer-use crossing, one clause per
#: residue state `ui_transaction` computes (roadmap item 522, issue #1293).
#:
#: THE VOCABULARY IS DERIVED, NOT RESTATED. `_residue_caveats` builds the
#: printed lines from `uitx.WEAKEST_FIRST` and refuses to build them at all
#: when the two sets differ, so the English note below and the states the
#: report actually tags cannot drift apart. That is the same shape as the
#: `layer_state.OUTCOMES` set-equality oracle in
#: `tests/test_ui_transaction_phases_522.py`: one definition, checked, rather
#: than a second copy kept by hand.
#:
#: The clause each state gets is the reason this mapping exists. One sentence
#: used to cover all five, and it was false for two of them: it told an
#: auditor that a crossing "left the system with nothing done about it ... so
#: it can be handled out of band", which is wrong for `untouched` (a read
#: changed nothing, so there is nothing to handle) and wrong for
#: `uncompensated` (no inverse exists, so it cannot be handled by running
#: one). Those two readings are what item 522 measured and what this note now
#: states separately.
OUT_OF_BAND: dict[str, str] = {
    uitx.UNREGISTERED:
        "an `unregistered` computer-use crossing left the system and an "
        "inverse for it EXISTS that nobody declared. That one can be handled "
        "out of band, and this report cannot tell you with what: the "
        "declaration that would have named the inverse is the thing that is "
        "missing.",
    uitx.UNCOMPENSATED:
        "an `uncompensated` computer-use crossing left the system and NO "
        "inverse exists. It cannot be handled out of band by running one, and "
        "no run of any compensation set changes that. It is residue and this "
        "report names it as residue.",
    uitx.COMPENSATED:
        "a `compensated` computer-use crossing left the system and an offset "
        "landed. The offset is not a restoration: the first crossing still "
        "happened and anything that already observed it still observed it "
        "(paper §6.1).",
    uitx.RESTORED:
        "a `restored` computer-use crossing had its declared inverse run and "
        "the state the step changed is back the way it was. What the step "
        "showed or sent on the way there still left the system; `restored` "
        "is a claim about the target's state, not about observation.",
    uitx.UNTOUCHED:
        "an `untouched` computer-use crossing changed no state the target "
        "owns. There is nothing to restore and nothing to handle out of "
        "band, and a report that asks an auditor to handle it is wrong.",
}


def _residue_caveats() -> list[str]:
    """The DOES NOT PROVE clauses for the computer-use residue states, weakest
    first — one per state, built from `uitx.WEAKEST_FIRST` rather than written
    out again.

    FAILURE DIRECTION: a state that `ui_transaction` computes and this module
    has no clause for fails the import, loudly, here. The alternative is a
    report that tags a crossing with a word its own honest-scope header never
    explains, and a header that goes quiet about a state is the defect this
    function exists to prevent.
    """
    states, clauses = set(uitx.WEAKEST_FIRST), set(OUT_OF_BAND)
    if states != clauses:
        raise AssertionError(
            "erase_report.OUT_OF_BAND and ui_transaction.WEAKEST_FIRST "
            "disagree: no clause for "
            f"{sorted(states - clauses) or 'nothing'}, clause for unknown "
            f"state {sorted(clauses - states) or 'nothing'}. The DOES NOT "
            "PROVE note must name every residue state the report can tag.")
    return [OUT_OF_BAND[state] for state in uitx.WEAKEST_FIRST]


HONEST_SCOPE = {
    "title": "What this report proves — and what it does not",
    "proves": [
        "in-process state gone: booting and tearing down the composition on "
        "the runtime returns the registry, provisions, effect disposables and "
        "event listeners to baseline (R4, no residue). The realm's components "
        "are torn down as part of that proof.",
        "boundary crossings enumerated: every emission and reached host extern "
        "the realm's components make is listed, each marked compensated or "
        "bare.",
        "other realms untouched: withdrawing the realm's components cannot "
        "orphan a consumer in another realm (G2 makes each `(key, realm)` "
        "provision unique); the `survivors` set is the exact proof.",
    ],
    "doesNotProve": [
        "compensation is NOT inversion (paper §6.1). A `compensate` clause is "
        "a second boundary crossing chosen to offset the first; it does not "
        "un-issue it. This report ENUMERATES the exposure — it does not undo "
        "it.",
        "external erasure: data that already crossed the boundary (a replica, "
        "a downstream trigger, a webhook, a human that observed a crossing) is "
        "outside this system and outside this proof. The state-gone proof is "
        "about in-process runtime state only.",
        "a bare emission or bare host extern left the system with nothing "
        "done about it; the report lists it precisely so it can be handled "
        "out of band. `bare` is still the right word for those: nothing "
        "classifies them more finely, and the two-state tag says everything "
        "the boundary surface knows.",
        *_residue_caveats(),
    ],
    "reference": "paper §6.1; docs/replay.md §4.2; docs/erase-report.md",
}


# --------------------------------------------------------------- realm model

def _isolated_realms(entry: dict) -> set[str]:
    """The set of realms a component isolates any of its keys into. The empty
    `SHARED_REALM` is deliberately excluded — a component that isolates nothing
    lives in the shared realm and is not a member of any named realm."""
    realms = set((entry.get("isolate") or {}).values())
    realms.discard(SHARED_REALM)
    return realms


def realms_of(ir: dict, index: Composition | None = None) -> list[str]:
    """Every named realm the composition declares, sorted. `index` is the
    Composition the caller already built (issue #4411); when it is None one
    is built here."""
    if index is None:
        index = Composition(ir)
    found: set[str] = set()
    for entry in index.entries.values():
        found |= _isolated_realms(entry)
    return sorted(found)


def _members(index: Composition, realm: str) -> list[str]:
    """Components with at least one key isolated into `realm`, in load order."""
    members = [name for name, entry in index.entries.items()
               if realm in _isolated_realms(entry)]
    order = {name: i for i, name in enumerate(index.load_order)}
    return sorted(members, key=lambda n: (order.get(n, len(order)), n))


# --------------------------------------------------------------- sections

def _in_realm_keys(index: Composition, component: str, realm: str) -> list[str]:
    """The provision/injection keys `component` isolates into `realm`."""
    entry = index.entries.get(component) or {}
    return sorted(k for k in (entry.get("isolate") or {})
                  if (entry.get("isolate") or {}).get(k) == realm)


def _provisions(index: Composition, members: list[str], realm: str) -> list[dict]:
    """The provisions the realm's members serve into this realm — the
    in-process state an erasure eliminates."""
    out = []
    for name in members:
        entry = index.entries.get(name) or {}
        for key in entry.get("provides") or []:
            if index.realm(name, key) == realm:
                out.append({"key": key, "realm": realm, "provider": name})
    return sorted(out, key=lambda p: (p["key"], p["provider"]))


def _is_network_cap(cap: object) -> bool:
    """A capability token names the network boundary iff it is `net.*` — the
    scope `import openapi` gives a compensate-grade endpoint (item 254 §4,
    `import_openapi._net_cap`). The `*` first-class widening is deliberately NOT
    network: an unnameable boundary is not proven to be an API crossing."""
    return isinstance(cap, str) and cap.startswith("net.")


def _is_network(crossing: dict) -> bool:
    return any(_is_network_cap(c) for c in (crossing.get("capabilities") or []))


def _network_boundary(all_cross: list[dict], witnessed: list[dict]) -> dict:
    """Item 254 / item 248 measurement, extended to the wire. Roll the crossings
    whose capability scope is a `net.*` cap into the one number item 254 promises:
    the fraction of the realm's API traffic that became witnessed (revertible) or
    compensable (an offset attached), the honest remainder left bare.

    A witnessed[net.*] inverse is host-restorable and counts as the strongest end
    (revertible); a compensate-bearing net emission counts as compensable; a bare
    net emission is the residue. Compensation is not inversion (§6.1): a
    compensable crossing still left the system — this counts *what was done about
    it*, not whether observation was undone."""
    net_irreversible = [c for c in all_cross if _is_network(c)]
    net_witnessed = [c for c in witnessed if _is_network(c)]
    compensated = [c for c in net_irreversible if c["compensated"]]
    bare = [c for c in net_irreversible if not c["compensated"]]
    total = len(net_irreversible) + len(net_witnessed)
    compensable = len(compensated) + len(net_witnessed)
    fraction = round(compensable / total, 4) if total else None
    return {
        "total": total,
        "witnessedCount": len(net_witnessed),
        "compensatedCount": len(compensated),
        "compensableCount": compensable,
        "bareCount": len(bare),
        "compensableFraction": fraction,
        "compensableTokens": sorted(
            c["token"] for c in compensated + net_witnessed if c.get("token")),
        "bareTokens": sorted(c["token"] for c in bare if c.get("token")),
        "note": "the fraction of this realm's network (API) boundary crossings "
                "that became witnessed (revertible) or compensable (an offset "
                "attached); the remainder is bare emission. Compensation is not "
                "inversion (§6.1) — a compensable crossing still left the system, "
                "it is not un-issued.",
    }


def _ui_residue(crossing: dict) -> str | None:
    """The item-522 residue state of a crossing whose capability is a
    computer-use verb, or `None` for every other crossing.

    `None` is the whole compatibility story: a composition that crosses no
    computer-use verb gets `None` on every crossing, no `uiResidue` section,
    and a report byte-identical to the one before this change. The split only
    speaks where the registry can tell it something.

    WHY IT EXISTS. `bare` is one word covering three outcomes, and two of the
    three readings are false for a computer-use verb. Measured on the item-525
    flagship agent before this change: `read_pane` (`screen.observe`, a READ)
    and `actuate` (`ui.click`, no inverse EXISTS) both printed `[BARE]`, under
    a note reading "a bare crossing left the system with nothing done about it
    ... so it can be handled out of band". Nothing needs handling for the read,
    and nothing CAN be done about the click. `compensated` collapses the same
    way at the other end: a `ui.text` inverse RESTORES the field it typed into,
    which is a stronger fact than an offset that merely counteracts.
    """
    for cap in crossing.get("capabilities") or []:
        state = uitx.residue_state(cap, bool(crossing.get("compensated")))
        if state is not None:
            return state
    return None


def _ui_residue_section(all_cross: list[dict]) -> dict | None:
    """The realm's computer-use revert split, or `None` when the realm crosses
    no computer-use verb (so a UI-free report is unchanged).

    Five DISJOINT lists under five names. A revert reports what it RESTORED
    and what it only COMPENSATED separately: they are different facts about
    the world and one word for both is the defect this section removes. The
    aggregate is the WEAKEST part (item 546 rule 3, PR #1256), so a realm with
    one uncompensated click does not read as compensated because four other
    steps were."""
    steps = []
    for crossing in all_cross:
        for cap in crossing.get("capabilities") or []:
            if uitx.residue_state(cap, bool(crossing.get("compensated"))) \
                    is not None:
                steps.append((crossing.get("name") or crossing.get("label")
                              or crossing.get("token"), cap,
                              bool(crossing.get("compensated"))))
                break
    if not steps:
        return None
    report = uitx.revert_report(steps)
    report["note"] = (
        "the computer-use split (roadmap item 522). `untouched` is a read and "
        "is NOT residue; `restored` put the state back; `compensated` attached "
        "an offset that is not a restoration; `uncompensated` has no inverse "
        "and never will; `unregistered` had one and nobody declared it. The "
        "aggregate is the WEAKEST of these, never their average.")
    report["meaning"] = {state: uitx.MEANING[state]
                         for state in uitx.WEAKEST_FIRST
                         if report.get(state)}
    return report


def _relayed_emissions(index: Composition) -> dict:
    """The approval class map's relaxed service emissions, over this index."""
    from .mcp.approval import ClassMap  # noqa: PLC0415 - lazy, avoids a cycle
    return ClassMap(index.ir, index=index).relayed_emissions()


def _crossings(index: Composition, members: list[str],
               residue: list | None = None) -> dict:
    """Aggregate the G8 boundary surface of the realm's members: every
    emission and reached host extern, each tagged bare / compensated /
    unresolved (item 247 gap 2, docs/design/247-compensate.md Decision 2).

    Read straight from `query.Composition`'s per-scope facts — the same
    surface `revl audit` prints, so this can never disagree with it.

    `residue` is the runtime `compensation-residue` from an abort / `revl
    recover`. When given, a compensated crossing whose offset did not land is
    lifted into the third state `unresolved`; when omitted the report is the
    static two-state (bare/compensated) surface, byte-identical to before."""
    emissions: list[dict] = []
    externs: list[dict] = []
    witnessed: list[dict] = []
    widenings: list[dict] = []
    relayed: list[dict] = []
    local: list[dict] = []
    seen_relay: set = set()
    # issue #1707: the service emissions the approval class map relaxed to
    # their target's class (a class-preserving relay). They cross no boundary
    # themselves, the target's crossings are listed where they land, so they
    # are listed apart and kept out of the irreversible totals. Read from the
    # class map itself, so the two folds cannot disagree about a relay.
    relays = _relayed_emissions(index)
    seen_emit: set = set()
    seen_host: set = set()
    seen_witnessed: set = set()
    seen_local: set = set()
    seen_widen: set = set()
    for name in members:
        for scope_id in index.scopes_of.get(name, []):
            scope = index.scopes[scope_id]
            facts = scope["facts"]
            # issue #1707: the witnessed externs whose declared inverse THIS
            # scope actually registers (effect-position acquisitions), read off
            # the same predicate `approval.ClassMap` consults, so the two folds
            # cannot disagree about whether a witnessed crossing is revertible.
            registered = index.witnessed_registered(scope["nodes"])
            # the `*` first-class-value widening, off the SAME detection
            # `approval.ClassMap` raises a class-(c) crossing for
            # (`Composition.value_widens`, item 414). An emitting callable
            # handed on as a value escapes this scope and may be dispatched by
            # whoever receives it, reaching a boundary no `emission[...]` list
            # can name (`*`). Without this the erase report was a second class
            # fold blind to the widening, so an emission reached through a
            # first-class dispatched callable was omitted while the report
            # claimed every emission is listed (a false-safe). One `*` crossing
            # per component, matching the audit surface's own `*` entry.
            if index.value_widens(scope["nodes"]) and name not in seen_widen:
                seen_widen.add(name)
                widenings.append({
                    "component": name, "scope": scope["kind"],
                    "capability": "*", "actionClass": "c",
                    # a `*` widening carries no compile-time compensate clause
                    # and can never be proven reversible; bare by construction.
                    "compensated": False,
                    "token": f"widen:{name}:*",
                    "note": "an emitting callable is handed on as a value; the "
                            "boundary it may reach cannot be named (`*`), so it "
                            "cannot be proven reversible",
                })
            for fact in facts["emissions"]:
                mark = (name, fact["key"], fact["method"])
                relay_cls = relays.get((scope_id, fact["key"], fact["method"]))
                if relay_cls is not None:
                    if mark not in seen_relay:
                        seen_relay.add(mark)
                        relayed.append({
                            "component": name, "scope": scope["kind"],
                            "key": fact["key"], "method": fact["method"],
                            "label": f"{fact['key']}.{fact['method']}",
                            "actionClass": relay_cls, "relay": True,
                            "token": f"relay:{name}:{fact['key']}.{fact['method']}",
                        })
                    continue
                if mark in seen_emit:
                    continue
                seen_emit.add(mark)
                emissions.append({
                    "component": name, "scope": scope["kind"],
                    "key": fact["key"], "method": fact["method"],
                    "service": fact.get("service"),
                    "label": f"{fact['key']}.{fact['method']}",
                    "compensated": bool(fact["compensated"]),
                    # a service-op emission fires at the call — class (c) (item
                    # 245, Decision 2); deferral is an extern-declaration property,
                    # not spellable on a service method.
                    "actionClass": "c",
                    # item 254: the capability the crossing is scoped to, so the
                    # network-boundary fold (§4) can tell an API crossing from an
                    # in-process one. A service-op emission is scoped to its
                    # service, never a `net.*` cap.
                    "capabilities": [fact["service"]] if fact.get("service") else [],
                    "token": f"emit:{name}:{fact['key']}.{fact['method']}",
                })
            for fact in facts["externs"]:
                # issue #1707: revertibility is REGISTRATION, and registration is
                # a property of the call site (see
                # `Composition.witnessed_registered`). A witnessed extern reached
                # where its inverse is NOT registered — a `let`/`return` call in a
                # provide-method body, which the checker's effect-position refusal
                # did not cover — fires the host mutation and registers nothing,
                # so it is a class-(c) crossing: it falls through to the
                # irreversible `externs` bucket below, keeping this fold in step
                # with `approval.ClassMap` (item 414).
                unregistered_witness = (fact.get("class") == "witnessed"
                                        and fact["name"] not in registered)
                if not fact.get("emission") and not unregistered_witness:
                    # item 246 (closing the noted gap): a witnessed extern crosses
                    # the boundary too (item 243), but it is REVERTIBLE by its
                    # registered inverse — class (a), auto-approved silently. It is
                    # kept in its OWN bucket, tagged actionClass "a", and never
                    # folded into the bare/compensated residue totals, which count
                    # only irreversible crossings. Other non-emission host code
                    # (pure/acquire) is not a boundary crossing at all.
                    #
                    # item 2146: a `local` extern (a durable write to local state)
                    # is the third case this branch now names. It is NOT a
                    # boundary crossing — nothing leaves the system, so nothing
                    # pends and there is no irreversible residue — but it IS a
                    # host surface a reach audit has to enumerate, which is
                    # exactly the pair the class exists to separate. It gets its
                    # own bucket for the same reason `witnessed` does: folding it
                    # into `externs` would count a local write as an irreversible
                    # boundary crossing, which is the false claim the issue is
                    # about. No `actionClass`: the (a)/(b)/(c) classes describe
                    # crossings, and this is not one.
                    if fact.get("class") == "local":
                        mark = (name, fact["name"])
                        if mark not in seen_local:
                            seen_local.add(mark)
                            local.append({
                                "component": name, "scope": scope["kind"],
                                "name": fact["name"], "class": "local",
                                "crossing": False,
                                "token": f"local:{name}:{fact['name']}"})
                    if fact.get("class") == "witnessed":
                        mark = (name, fact["name"])
                        if mark not in seen_witnessed:
                            seen_witnessed.add(mark)
                            wentry = index.externs.get(fact["name"]) or {}
                            witnessed.append({
                                "component": name, "scope": scope["kind"],
                                "name": fact["name"], "class": "witnessed",
                                "actionClass": "a", "revertible": True,
                                # item 254: caps so a witnessed[net.*] inverse is
                                # counted as the compensable-or-better end of the
                                # network boundary.
                                "capabilities": sorted(
                                    wentry.get("capabilities") or []),
                                "token": f"witnessed:{name}:{fact['name']}"})
                    continue
                mark = (name, fact["name"])
                if mark in seen_host:
                    continue
                seen_host.add(mark)
                # item 254: an emission EXTERN may OWN its reversal through an
                # extern-declared `compensate` slot (the shape `import openapi`
                # emits for a compensate-grade endpoint, wired to fire at teardown
                # by commit fd88791). Read that clause off the extern IR entry —
                # the per-scope fact does not carry it — so a compensate-bearing
                # network emission is tagged `compensated`, not misreported bare.
                ext_entry = index.externs.get(fact["name"]) or {}
                externs.append({
                    "component": name, "scope": scope["kind"],
                    "name": fact["name"], "class": fact.get("class"),
                    # item 245, Decision 2: the (a)/(b)/(c) action class off the
                    # checked classification. A deferred emission is class (b);
                    # any other reached emission extern is class (c).
                    "actionClass": "b" if fact.get("deferred") else "c",
                    "backends": fact.get("backends") or [],
                    # item 254: the extern's declared capability scope, so a
                    # `net.*` emission extern is recognised at the network boundary.
                    "capabilities": sorted(ext_entry.get("capabilities") or []),
                    # compensated iff the extern DECLARES a `compensate` slot (an
                    # offset attached, item 247). Absent = bare, as before.
                    "compensated": ext_entry.get("compensate") is not None,
                    "token": f"host:{name}:{fact['name']}",
                    # issue #1707: a `witnessed` extern in this bucket is one
                    # whose inverse is NOT registered at this call site, and the
                    # class name alone would read as revertible.
                    **({"registered": False,
                        "note": "a witnessed extern whose declared inverse is not "
                                "registered at this call site (the call is not an "
                                "effect-position acquisition), so nothing can undo "
                                "it"} if unregistered_witness else {}),
                })
    emissions.sort(key=lambda e: (e["component"], e["label"]))
    relayed.sort(key=lambda e: (e["component"], e["label"]))
    externs.sort(key=lambda e: (e["component"], e["name"]))
    witnessed.sort(key=lambda e: (e["component"], e["name"]))
    local.sort(key=lambda e: (e["component"], e["name"]))
    widenings.sort(key=lambda e: (e["component"], e["scope"]))
    # a `*` widening is an irreversible (class-(c)) crossing, so it is folded
    # into the bare/compensated totals alongside emissions and host externs,
    # unlike the class-(a) `witnessed` bucket, which stays separate. It is
    # always bare (nothing can compensate an unnameable boundary).
    all_cross = emissions + externs + widenings
    # item 247 gap 2: overlay the runtime residue to split the compensated
    # crossings into those that landed and those left unresolved. With no
    # residue this leaves every compensated crossing compensated and the
    # unresolved set empty — the pre-247 two-state surface, byte-identical.
    partition = classify_compensation(all_cross, residue)
    bare = [c for c in all_cross if not c["compensated"]]
    compensated = [c for c in all_cross if c["compensated"]]
    unresolved = partition["unresolved"]
    unresolved_tokens = sorted(
        c["token"] for c in unresolved if c.get("token"))
    network = _network_boundary(all_cross, witnessed)
    # item 522: tag each crossing with its computer-use residue state, and fold
    # the realm's computer-use crossings into the five-way revert split. Both
    # are additive and both are `None`/absent for a realm that crosses no
    # computer-use verb, so every existing report is byte-identical.
    for crossing in all_cross:
        state = _ui_residue(crossing)
        if state is not None:
            crossing["uiResidue"] = state
    ui_residue = _ui_residue_section(all_cross)
    return {
        "emissions": emissions,
        "externs": externs,
        # item 246: witnessed (class-(a)) crossings, additive and separate from
        # the irreversible totals — a reader that wants the auto-approve action
        # class off the aggregation finds it here, tagged actionClass "a".
        "witnessed": witnessed,
        # item 2146: `local` externs — durable writes to local state that cross
        # no boundary. Listed (the reach surface the issue asks to be able to
        # enumerate) and deliberately NOT counted in `total`/`bareCount`/
        # `compensatedCount`: a local write is not an irreversible crossing, and
        # nothing left the system for a compensation to offset. Only present
        # when there is one, so a realm with no local write is byte-identical.
        **({"local": local} if local else {}),
        # item 414: the `*` first-class-value widenings (class (c), capability
        # `*`), enumerated so an emission reached through a first-class
        # dispatched callable is no longer invisible to the completeness claim.
        # Folded into the totals below (they are irreversible), and also listed
        # here so a reader can find the widening crossings on their own. Empty
        # (and the totals unchanged) for a realm that widens nothing.
        "widenings": widenings,
        # issue #1707: class-preserving relays, listed and never counted. Only
        # present when there is one, so a relay-free report is byte-identical.
        **({"relayed": relayed} if relayed else {}),
        "total": len(all_cross),
        # `compensatedCount` counts crossings with an offset ATTACHED (the
        # static compile-time judgment), unchanged for back-compat. The runtime
        # overlay of which attached offsets did NOT land is `unresolvedCount`
        # below — additive, so the static report is byte-identical without it.
        "compensatedCount": len(compensated),
        "bareCount": len(bare),
        "bareTokens": sorted(c["token"] for c in bare),
        # item 247 gap 2: the third state. Empty (and unresolvedCount 0) when no
        # residue was supplied, so the static report is unchanged.
        "unresolved": unresolved,
        "unresolvedCount": len(unresolved),
        "unresolvedTokens": unresolved_tokens,
        # item 254 (item 248's measurement, extended to the network boundary):
        # of the crossings scoped to a `net.*` capability — the realm's API
        # traffic — the fraction that became WITNESSED (revertible) or
        # COMPENSABLE (an offset attached), with the bare-emission remainder
        # named. Empty (`total` 0, `compensableFraction` None) for a realm that
        # touches no network boundary, so a network-free report is byte-identical
        # but for this additive member.
        "networkBoundary": network,
        # item 522 (issue #1196): the computer-use revert split. Absent for a
        # realm that crosses no computer-use verb — which is every realm in the
        # tree today — so a report without one is unchanged.
        **({"uiResidue": ui_residue} if ui_residue is not None else {}),
        "note": "a crossing is bare when nothing was done about it, "
                "compensated when an offset landed, unresolved when an offset "
                "was owed but did not land. Compensation is not inversion "
                "(paper §6.1): a compensated crossing still left the system, "
                "and an unresolved one is still out there.",
    }


def _others_untouched(ir: dict, index: Composition, members: list[str],
                      realm: str) -> dict:
    """Withdraw the realm's components and read the exact fallout. `survivors`
    (EXACT, from `query.withdrawal`) is the proof that no component outside the
    realm loses a provision — G2 makes cross-realm orphaning impossible."""
    member_set = set(members)
    gone: set = set(members)
    per_member = []
    for name in members:
        w = withdrawal(ir, name, index)
        cascade = [c["component"] for c in w["cascade"]]
        gone.update(cascade)
        per_member.append({
            "component": name, "provides": w["provides"],
            "cascade": cascade, "survivors": w["survivors"],
        })

    outside = sorted(set(index.entries) - member_set)
    # a breach is a component OUTSIDE the realm that erasing the realm breaks.
    # Under G2 this is provably empty for realm-isolated provisions.
    breached = sorted(gone - member_set)
    survivors = sorted(set(index.entries) - gone)

    # realm of every other component, so the auditor sees which realms the
    # survivors belong to.
    others_by_realm: dict[str, list[str]] = {}
    for name in outside:
        for r in sorted(_isolated_realms(index.entries[name])) or [SHARED_REALM]:
            others_by_realm.setdefault(r, []).append(name)

    return {
        "withdrawnComponents": members,
        "survivors": survivors,
        "outsideRealm": outside,
        "breached": breached,
        "untouched": not breached,
        "otherRealms": {r: names for r, names in sorted(others_by_realm.items())
                        if r != realm},
        "perMember": per_member,
        "guarantee": "EXACT — G2 makes each `(key, realm)` provision unique, so "
                     "a realm's components have no consumers in another realm; "
                     "G3 makes the cascade terminate. `survivors` is the exact "
                     "set that keeps every provision.",
    }


def _prove_no_residue(ir: dict) -> dict:
    """Boot the composition on the runtime and tear it down, returning the R4
    no-residue proof. Reuses `Session.load`/`Session.unload` verbatim — the
    one authoritative teardown proof, not a re-derived one.

    When the cordis runtime is not installed this returns a `proven: None`
    stub with the reason, so the static sections still render; the runtime
    proof is the one section that needs the backend."""
    from .mcp.session import Session, SessionError  # noqa: PLC0415 — lazy: cordis

    session = Session()
    try:
        session.load(ir)
    except SessionError as error:
        return {"available": False, "proven": None, "reason": str(error)}
    try:
        result = session.unload()
    except SessionError as error:  # pragma: no cover — load succeeded
        return {"available": False, "proven": None, "reason": str(error)}
    return {
        "available": True,
        "proven": bool(result["noResidue"]),
        "checks": result["checks"],
        "detail": result["detail"],
        "note": "R4: after teardown the registry, provisions, effect "
                "disposables and event listeners are all back to baseline. "
                "This is in-process state only — it does not speak to data "
                "that already crossed the boundary.",
    }


# --------------------------------------------------------------- entry point

def build_report(ir: dict, realm: str, *, prove_residue: bool = True,
                 compensation_residue: list | None = None) -> dict:
    """The composed, versioned erase-report for one realm.

    `prove_residue=False` skips the runtime section (for a pure static report
    or where the cordis runtime is unavailable).

    `compensation_residue` (item 247 gap 2) is the runtime `compensation-
    residue` from an abort / `revl recover`. When given, the boundary-crossings
    section reports the third audit state `unresolved` for any compensated
    crossing whose best-effort offset did not land; when omitted the crossings
    section is the static two-state (bare/compensated) surface, unchanged."""
    index = Composition(ir)
    known = realms_of(ir, index)
    if realm not in known:
        return {
            "ok": False, "kind": ERASE_REPORT_KIND,
            "schema_version": ERASE_REPORT_VERSION,
            "error": f"unknown realm: {realm!r}",
            "knownRealms": known,
        }

    members = _members(index, realm)
    residue = _prove_no_residue(ir) if prove_residue else {
        "available": False, "proven": None, "reason": "runtime proof skipped"}
    provisions = _provisions(index, members, realm)

    components = []
    for name in members:
        entry = index.entries.get(name) or {}
        components.append({
            "component": name,
            "keys": _in_realm_keys(index, name, realm),
            "provides": sorted(entry.get("provides") or []),
            "injects": sorted(entry.get("inject") or []),
        })

    state_gone = {
        "provisionsErased": provisions,
        "noResidueProof": residue,
        # the whole realm's in-process state is gone iff the teardown proof
        # holds (or, if the runtime is unavailable, this is unproven).
        "proven": residue.get("proven"),
    }
    crossings = _crossings(index, members, compensation_residue)
    others = _others_untouched(ir, index, members, realm)
    # item 522: the static transaction plan for each of the realm's provide
    # methods that crosses a computer-use verb — the phase eligibility, the
    # confirmation state and the postcondition state, per step, in source
    # order. `[]` for every composition in the tree today, so a report without
    # one is unchanged.
    #
    # `approval_tokens` is empty here ON PURPOSE. The erase report is not
    # handed a policy, so it reports the state a crossing is in with NO
    # operator rule raising it, which is `unconfirmed` for every actuating
    # step. That is the state this item exists to make visible: the gap is not
    # that revl allows the click, it is that nothing said the click was
    # unconfirmed. Enumerating them by name is what stops the absence of a
    # policy rule from being silence.
    transactions = [plan for plan in uitx.plans(ir)
                    if plan.get("component") in set(members)]

    return {
        "ok": True,
        "kind": ERASE_REPORT_KIND,
        "schema_version": ERASE_REPORT_VERSION,
        "realm": realm,
        "knownRealms": known,
        "honestScope": HONEST_SCOPE,
        "components": components,
        "inProcessStateGone": state_gone,
        "boundaryCrossings": crossings,
        # item 522 (issue #1196): absent for a realm with no computer-use verb.
        **({"uiTransactions": transactions} if transactions else {}),
        "otherRealmsUntouched": others,
        "summary": {
            "components": len(members),
            "provisionsErased": len(provisions),
            "boundaryCrossings": crossings["total"],
            "bareCrossings": crossings["bareCount"],
            "compensatedCrossings": crossings["compensatedCount"],
            "unresolvedCrossings": crossings["unresolvedCount"],
            # item 254: the network-boundary headline (item 248, extended). 0 /
            # None for a realm that touches no `net.*` cap.
            "networkCrossings": crossings["networkBoundary"]["total"],
            "networkCompensableFraction":
                crossings["networkBoundary"]["compensableFraction"],
            "stateGoneProven": residue.get("proven"),
            # item 522: the weakest computer-use residue state in the realm, or
            # `None` when the realm crosses no computer-use verb. The WEAKEST,
            # never an average — one uncompensated click is not diluted by four
            # clean steps (item 546 rule 3).
            "uiResidueAggregate":
                (crossings.get("uiResidue") or {}).get("aggregate"),
            "otherRealmsUntouched": others["untouched"],
        },
    }


# --------------------------------------------------------------- rendering

#: item 522: the tag a computer-use crossing prints instead of the two-state
#: `[compensated]` / `[BARE]`. Upper case is reserved for the states that are
#: RESIDUE AN AUDITOR MUST HANDLE, so the shout means the same thing it always
#: meant in this report and `[untouched]` never shouts at a reader about a read.
_UI_TAG: dict[str, str] = {
    uitx.UNTOUCHED: "[untouched]",
    uitx.RESTORED: "[restored]",
    uitx.COMPENSATED: "[compensated]",
    uitx.UNCOMPENSATED: "[UNCOMPENSATED]",
    uitx.UNREGISTERED: "[UNREGISTERED]",
}


def _tag(crossing: dict) -> str:
    """The residue tag for one crossing. A computer-use crossing prints its
    item-522 state; every other crossing prints the two-state tag it always
    printed, so a report over a composition with no computer-use verb is
    byte-identical to the one before this change."""
    state = crossing.get("uiResidue")
    if state in _UI_TAG:
        return _UI_TAG[state]
    return "[compensated]" if crossing.get("compensated") else "[BARE]"


def render(report: dict) -> str:
    """Human rendering. The structured report is the product; this is the
    auditor's readable view — the header states scope first, every claim
    carries its own precision."""
    if not report.get("ok"):
        lines = [f"error: {report.get('error')}"]
        if report.get("knownRealms"):
            lines.append("  known realms: " + ", ".join(report["knownRealms"]))
        return "\n".join(lines)

    realm = report["realm"]
    scope = report["honestScope"]
    out = [
        f"REALM ERASURE REPORT — realm `{realm}`",
        f"  {report['kind']} v{report['schema_version']}",
        "",
        f"  {scope['title']}",
        "  PROVES:",
    ]
    out += [f"    + {line}" for line in scope["proves"]]
    out.append("  DOES NOT PROVE:")
    out += [f"    - {line}" for line in scope["doesNotProve"]]
    out.append(f"    ({scope['reference']})")

    out.append("")
    out.append("  realm components: "
               + ", ".join(c["component"] for c in report["components"]))

    # 1. state gone
    state = report["inProcessStateGone"]
    residue = state["noResidueProof"]
    out.append("")
    out.append("  [1] IN-PROCESS STATE GONE")
    prov = state["provisionsErased"]
    out.append("      provisions erased: " + (", ".join(
        f"{p['key']}@{p['realm']} (was {p['provider']})" for p in prov) or "none"))
    if residue.get("available"):
        verdict = "PROVEN — no residue" if residue["proven"] else "FAILED — residue left"
        out.append(f"      runtime teardown (R4): {verdict}")
        for name, ok in residue["checks"].items():
            out.append(f"        {'ok ' if ok else 'FAIL'} {name}")
    else:
        out.append(f"      runtime teardown (R4): NOT RUN — {residue.get('reason')}")
    out.append(f"      note: {residue.get('note', '')}".rstrip())

    # 2. crossings
    cross = report["boundaryCrossings"]
    unresolved_n = cross.get("unresolvedCount", 0)
    out.append("")
    header = (f"  [2] BOUNDARY CROSSINGS — {cross['total']} "
              f"({cross['compensatedCount']} compensated, {cross['bareCount']} bare")
    header += f", {unresolved_n} UNRESOLVED)" if unresolved_n else ")"
    # item 522: the two-state counts above are kept byte-for-byte (a consumer
    # gates on them), and they are COARSE for a computer-use crossing — they
    # count a read as bare. Say so on the same line rather than leaving the
    # headline number to be read as the finding.
    if cross.get("uiResidue"):
        header += ("  [computer-use crossings are counted coarsely here; the "
                   "split below is the finding]")
    out.append(header)
    if not cross["emissions"] and not cross["externs"] \
            and not cross.get("widenings"):
        out.append("      none — this realm made no irreversible boundary "
                   "crossing (fully revertible, G8)")
    for c in cross["emissions"]:
        out.append(f"      {_tag(c):<14} {c['component']}  emit {c['label']}")
    # issue #1707: a class-preserving relay, named but not counted above.
    for c in cross.get("relayed") or []:
        out.append(f"      {'[RELAY (' + c['actionClass'] + ')]':<14} {c['component']}  "
                   f"emit {c['label']}  (forwards; its target's crossings are "
                   "listed where they land)")
    for c in cross["externs"]:
        # item 254: an emission extern that owns a `compensate` slot is
        # compensated, not bare (the network compensate-grade case).
        out.append(f"      {_tag(c):<14} {c['component']}  host {c['name']}()")
    # item 2146: a `local` extern — a host surface, named here so an audit of
    # this section sees the durable write, but NOT counted in `total` and NOT
    # tagged with an (a)/(b)/(c) action class, because it crosses no boundary.
    for c in cross.get("local") or []:
        out.append(f"      {'[LOCAL]':<14} {c['component']}  host "
                   f"{c['name']}()  (durable local write, not a boundary "
                   "crossing — asks no owner and leaves nothing to revert)")
    # item 414: a `*` widening, an emitting callable escaping in value
    # position, reaching a boundary that cannot be named.
    for c in cross.get("widenings") or []:
        out.append(f"      {'[BARE]':<14} {c['component']}  widen `*` "
                   "(first-class emitting callable escapes)")
    # item 247 gap 2: the unresolved residue, named so an operator sees exactly
    # which owed offset is still out in the world.
    for c in cross.get("unresolved") or []:
        rec = c.get("residue") or {}
        err = (rec.get("error") or {}).get("message", "")
        label = c.get("label") or c.get("method") or rec.get("method") or "?"
        comp = c.get("component") or rec.get("component") or "?"
        out.append(f"      {'[UNRESOLVED]':<14} {comp}  offset {label}"
                   + (f"  — {err}" if err else ""))
    # item 254: the network-boundary headline, printed only when the realm
    # actually touches a `net.*` cap so a network-free report is unchanged.
    net = cross.get("networkBoundary") or {}
    if net.get("total"):
        pct = f"{net['compensableFraction'] * 100:.1f}%"
        out.append(
            f"      network boundary: {net['compensableCount']} of "
            f"{net['total']} API crossing(s) witnessed/compensable ({pct}) — "
            f"{net['witnessedCount']} witnessed, {net['compensatedCount']} "
            f"compensated, {net['bareCount']} bare")
    # item 522: the computer-use revert split, printed only when the realm
    # crosses a computer-use verb. Five names for five outcomes, because a
    # revert reports what it RESTORED and what it only COMPENSATED separately.
    ui = cross.get("uiResidue")
    if ui:
        out.append("")
        out.append(f"      computer-use revert split (item 522) — aggregate: "
                   f"{ui['aggregate'].upper()} (the WEAKEST part, not the "
                   f"average)")
        for state in uitx.WEAKEST_FIRST:
            names = ui.get(state) or []
            if names:
                out.append(f"        {state:<14} {', '.join(names)}")
        order = ui.get("compensateOrder") or []
        out.append("        compensate LIFO: "
                   + (" -> ".join(order) if order
                      else "none — no step in this realm has an inverse to run"))
        out.append(f"        claim: {ui['claim']}")
        out.append(f"        note: {ui['note']}")
    out.append(f"      note: {cross['note']}")

    # 3. others untouched
    others = report["otherRealmsUntouched"]
    out.append("")
    verdict = ("PROVEN untouched" if others["untouched"]
               else f"BREACHED — {', '.join(others['breached'])}")
    out.append(f"  [3] OTHER REALMS UNTOUCHED — {verdict}")
    out.append("      withdrawing: " + ", ".join(others["withdrawnComponents"]))
    out.append("      survivors (keep every provision): "
               + (", ".join(others["survivors"]) or "none"))
    for r, names in others["otherRealms"].items():
        label = r or "(shared)"
        out.append(f"        realm `{label}`: {', '.join(names)}")
    out.append(f"      {others['guarantee']}")

    # 4. the computer-use transaction plan (item 522). Printed only for a realm
    # that crosses a computer-use verb, so every other report ends at [3].
    out += _render_transactions(report.get("uiTransactions") or [])

    return "\n".join(out)


def _render_transactions(plans: list[dict]) -> list[str]:
    """Section [4]: the static phase plan, per provide method.

    The word `PLAN` is load-bearing. Nothing here executes: revl does not run a
    phase, does not run a compensation, and does not drive a desktop (the
    substrate is roadmap item 539, upstream `inso1337/revl-harness#11`). This
    section says which phases each step is ELIGIBLE for, what confirmed it, and
    what its postcondition is worth — all decided at compile time."""
    if not plans:
        return []
    out = ["", "  [4] COMPUTER-USE TRANSACTION PLAN (item 522) — a static "
                "reading; revl executes no phase"]
    for plan in plans:
        out.append(f"      {plan['component']}.{plan['key']}."
                   f"{plan['method']}()")
        for step in plan["steps"]:
            out.append(
                f"        {step['extern']}() [{step['token']}] "
                f"{step['class']} | residue {step['residue']} | "
                f"{step['confirmation']} | {step['postcondition']}")
            out.append("            eligible phases: "
                       + ", ".join(step["eligiblePhases"]))
            checked = step.get("postconditionCheckedBy")
            if checked:
                out.append(
                    f"            postcondition read: {checked}() resolves "
                    f"the target this step acted on, from an observation "
                    f"taken after it")
        unconfirmed = plan.get("unconfirmedIrreversibleSteps") or []
        if unconfirmed:
            out.append(
                "        UNCONFIRMED AND UNCOMPENSATED: "
                + ", ".join(unconfirmed)
                + " — each leaves residue no inverse describes and no "
                  "authority required a human to see it. revl does not refuse "
                  "these (see the note below); it refuses to let them go "
                  "unnamed")
        unverified = plan.get("unverifiedSteps") or []
        if unverified:
            out.append(
                "        UNVERIFIED: " + ", ".join(unverified)
                + " — no read follows the actuation. A return value says the "
                  "actuation was delivered, which is not the claim that the "
                  "business effect occurred")
        unbound = plan.get("unboundPostconditionSteps") or []
        if unbound:
            out.append(
                "        READ NOT BOUND TO THE STEP: " + ", ".join(unbound)
                + " — a read follows and it checks something else: a "
                  "different target, or an observation taken before the "
                  "actuation. Position is not a postcondition (item 522 "
                  "slice 5)")
        undetectable = plan.get("undetectableFailureSteps") or []
        if undetectable:
            out.append(
                "        NO FAILURE DETECTION: " + ", ".join(undetectable)
                + " — these actuations carry no postcondition, so a failure "
                  "at one of them triggers no compensation run at all. A LIFO "
                  "run is started by an unmet postcondition, and a step with "
                  "no postcondition never reports one unmet")
        out += _render_runs(plan.get("compensationRuns") or [])
        out.append(
            "        note: the strongest postcondition word available here is "
            "`verified-against-untrusted-read`. The read came from the "
            "application under test, so it raises confidence and does not "
            "establish a fact. A confirmation is `confirmed-per-crossing` only "
            "when the `emit` carries an `Approval[C]` edge, which today can be "
            "minted only in a component activation body — a computer-use loop "
            "in a `provide` method cannot acquire one, which is why the "
            "unconfirmed steps above are named rather than refused "
            "(docs/design/553-ui-transaction-phases.md §3)")
    return out


def _render_runs(runs: list[dict]) -> list[str]:
    """The LIFO compensation run for each step whose failure this transaction
    can detect (roadmap item 522 slice 3, issue #1369).

    One run per step that HAS a postcondition, because that is what starts a
    run. The word `run` is as far as it goes: revl computes the order, the
    membership and the per-step outcome, and the compensating crossings are
    performed by the computer-use substrate (roadmap item 539), exactly as the
    actuations are."""
    if not runs:
        return []
    out = ["        LIFO COMPENSATION RUN, per detectable failure (item 522 "
           "slice 3) — revl computes the run; the substrate performs the "
           "crossings"]
    for run in runs:
        ran = ", ".join(f"{label}()" for label in run["ran"]) or "nothing"
        out.append(f"          if {run['failedStep']}() fails: {ran}")
        residue = [entry["step"] for entry in run["outcomes"]
                   if entry["executed"] and entry["outcome"] in uitx.RESIDUE]
        if residue:
            out.append("            residue after the run: "
                       + ", ".join(f"{label}() {state}" for label, state in (
                           (entry["step"], entry["outcome"])
                           for entry in run["outcomes"]
                           if entry["executed"]
                           and entry["outcome"] in uitx.RESIDUE)))
        # only the ACTUATIONS after the failure. A read that never executed is
        # not news; an actuation that never executed is the whole difference
        # between this run and the `compensateOrder` it is keyed against.
        never = [entry["step"] for entry in run["outcomes"]
                 if not entry["executed"] and entry["actuation"]]
        if never:
            out.append("            never executed, so nothing to undo: "
                       + ", ".join(f"{label}()" for label in never))
    return out

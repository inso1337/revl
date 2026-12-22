"""`revl canary` — progressive delivery with a derived rollback (roadmap §59).

`revl swap` (item 23) is an all-or-nothing cutover: predecessor drains, the
successor takes the whole service. A **canary** is the gradual form — run both
generations at once, hand the successor a *designated slice*, and decide on
evidence: promote to the remainder, or revert the slice. This module is the
orchestration; every mechanism it needs already landed, and it reuses each
rather than reinventing it.

  * **The slice is a realm (item 10), because G2 says it must be.** G2 forbids
    two providers of one key in one realm, so a canary provider serving the
    same key as the baseline can only exist in a *different* realm. A realm
    (a tenant instance, a sandbox, a percentage carved into its own realm) is
    therefore the natural unit of a canary, and G2 is never weakened to get it:
    the second provider is legal precisely because it is somewhere else.
    Selection is `placement.slice_partition`.

  * **The authority diff is a PRECONDITION of the comparison, not a stage
    beside it (item 543, issue #1222).** A canary decides on what its slice
    exhibits, and capability reach and taint edges are static properties of the
    program, so the rare path that widens them is exactly the one the slice
    does not take. `judge_authority` therefore runs before the timelines are
    built: a candidate that widens the G8 boundary surface is refused by name
    and its divergence result is never computed, so there is no expression in
    this module in which a clean comparison and a widened reach both appear.
    The diff is `src/revl/audit_diff.py`'s, the tree's existing
    authority-drift gate, reused the way `promote_admission` reuses
    `placement.swap_admission`.

  * **Divergence is a replay comparison, not a metric.** Both generations'
    activations are recorded *worlds* — ordered timelines of effects,
    provisions and boundary crossings (docs/replay.md), the same `replay.Step`
    vocabulary the backwards-replay engine records. The canary compares the
    baseline generation's timeline for the slice against the candidate's and
    reports the first step that differs, attributed to the exact `(component,
    realm)` that produced it. A step differs when its `(kind, label)` differs
    **or when the inverse/compensation it records differs**: the acquisition
    and the rollback are both behaviour, and the rollback is the half a promote
    hands to teardown. Divergence is a difference in the recorded world, named
    to a code site — never a threshold on a counter.

  * **Revert is the derived LIFO teardown of the slice, not a redeploy.** It
    reuses `erase_report.build_report(ir, realm)` verbatim: the runtime R4
    no-residue proof for in-process state, and the `survivors` set (EXACT, from
    `query.withdrawal`) proving every component *outside* the slice keeps every
    provision — the other N-1 tenants provably untouched. G2 is what makes that
    proof exact: a realm's provisions have no consumer in another realm, so
    tearing the slice down cannot orphan a sibling.

  * **Promote is item 23's swap, for the remainder.** Once the evidence says
    go, the sibling realms' providers are swapped to the candidate generation.
    This module reports the promote as *admissible* (reusing
    `placement.swap_admission`, the same gate a hot-swap runs) and leaves the
    execution to `revl swap` — the canary decides, swap acts.

SCOPE — the **stateless** canary. A canary provider serves a slice; promote via
swap; revert via LIFO teardown; divergence via replay comparison. Verified
state handoff (item 53) is NOT landed, so a *stateful* canary — one whose
candidate must inherit the baseline's effect-created world across the cutover —
is a follow-on, noted in docs/verified-canary.md, not built here. This module
does not schedule, discover, or ramp traffic percentages; it decides one slice
on recorded evidence and proves the revert clean.
"""

from __future__ import annotations

from dataclasses import dataclass

from ..errors import RevlError
from ..placement import slice_partition, swap_admission
from ..promotion_barrier import AUTHORITY_AXES
from .session import replay_module

CANARY_VERSION = "1.0"
CANARY_KIND = "revl.canary"


# --------------------------------------------------------------- slice model

@dataclass(frozen=True)
class CanarySlice:
    """The designated slice a canary serves: a realm, the providers that serve
    into it, its member components, and the remainder a promote would swap."""

    realm: str
    providers: dict          # {key: provider component}
    members: list            # component names isolating a key into the realm
    remainder_realms: list   # sibling realms a promote swaps
    remainder_providers: dict  # {realm: {key: provider}}

    @property
    def provider(self) -> str | None:
        """The single provider component of the slice (the common canary case:
        one provider per realm). ``None`` if the slice serves several keys from
        different components — the caller then names one explicitly."""
        names = sorted(set(self.providers.values()))
        return names[0] if len(names) == 1 else None


def select_slice(ir: dict, realm: str) -> CanarySlice:
    """Resolve the designated slice from the linked composition. Raises
    ``RevlError`` naming the known realms when `realm` is not one of them."""
    part = slice_partition(ir, realm)
    if not part["members"]:
        from ..placement import slice_realms  # noqa: PLC0415
        known = ", ".join(slice_realms(ir)) or "(none)"
        raise RevlError("<canary>", 0,
                        f"no realm {realm!r} in this composition",
                        f"known realms: {known}. A canary slice is a realm "
                        f"(a tenant, a sandbox); designate one that exists.")
    return CanarySlice(
        realm=realm,
        providers=part["providers"],
        members=part["members"],
        remainder_realms=part["remainderRealms"],
        remainder_providers=part["remainderProviders"],
    )


# --------------------------------------------------- recorded-world timeline

# the recorded fields `compare_timelines` keys on, in the order a divergence
# reports them. `kind` and `label` name what a step DID; `undo`/`compensate`
# name what it will take back, which the timeline records in the same `Step`'s
# detail. `slot` names WHICH ENTRY POINT reached the step — the position of the
# method inside the provide block. `origin` as a whole is deliberately absent:
# it carries the method's NAME, and keying that would report a rename as
# behavioural change. The part of it that says where a step is reached from is
# not provenance though, it is behaviour, and it is keyed as `slot`. Two
# generations that record the same steps from different methods have the same
# flat step list and different worlds: a step reached from `get` runs when a
# consumer reads, the same step reached from `set` runs when a consumer writes.
COMPARED_FIELDS = ("kind", "label", "undo", "compensate", "slot")

_INVERSE_FIELDS = {"undo": "inverse", "compensate": "compensation"}


def _slot_label(value) -> str:
    """Render a step's entry-point slot for a divergence report."""
    if value is None:
        return "the activation body"
    return f"method #{value} of the provide block"


def _step_key(step) -> tuple:
    """One recorded step's comparable content, aligned with ``COMPARED_FIELDS``.

    The inverse and the entry-point slot are read from the step's `detail`,
    which is where `_walk_steps` records them. A step kind that carries no
    inverse reports `None` for both inverse slots, so kinds that have none
    compare exactly as before; a step recorded outside any provided method —
    the activation body, and the provision itself — reports `None` for `slot`.
    """
    detail = step.detail if isinstance(step.detail, dict) else {}
    return (step.kind, step.label,
            detail.get("undo"), detail.get("compensate"),
            detail.get("slot"))


def _expr_label(expr) -> str:
    """A canonical, generation-comparable label for one IR expression. Two
    generations that call the same host/service op with the same literal args
    produce equal labels; a behavioural difference in the ACQUISITION produces
    a different one. The label describes the acquisition alone — what a step
    takes back lives in the step's `undo`/`compensate` detail and is compared
    there (`_step_key`), not here."""
    if not isinstance(expr, dict):
        return repr(expr)
    kind = expr.get("kind")
    if kind == "lit":
        return repr(expr.get("value"))
    if kind == "name":
        return str(expr.get("id"))
    if kind == "req":
        return str(expr.get("name"))
    if kind == "host":
        args = ", ".join(_expr_label(a) for a in expr.get("args") or [])
        return f"{expr.get('fn')}({args})"
    if kind == "call":
        target = _expr_label(expr.get("target"))
        args = ", ".join(_expr_label(a) for a in expr.get("args") or [])
        return f"{target}.{expr.get('method')}({args})"
    # a shape the walker does not special-case: fall back to a stable rendering
    return str(expr.get("kind"))


def _walk_steps(nodes, timeline, replay, origin: str, slot=None) -> None:
    """Append one `replay.Step` per boundary-relevant node, in source order.

    The recorded world of a provider is its activation body followed by each
    provided method — the ordered effects, provisions and emissions a
    generation performs. This is the substrate the canary compares; it uses the
    replay engine's own step vocabulary so a divergence reads in the same terms
    a step-back does.

    `origin` is the provenance string a divergence reads
    (`Provider:key.method`) and `slot` is the position of the method that
    reached these nodes inside its provide block, or `None` for the activation
    body and the provision itself. The slot is the half of that provenance that
    survives a rename: it says which entry point a step is reached from without
    naming it, so a step that MOVED between methods is a divergence while a
    renamed method is not.
    """
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        step = node.get("step")
        if step == "let-effect":
            label = f"let {node.get('bind')} = {_expr_label(node.get('acquire'))}"
            timeline._add(replay.KIND_EFFECT, label, node.get("bind"),
                          detail={"origin": origin, "slot": slot,
                                  "undo": _expr_label(node.get("undo"))})
        elif step == "effect":
            timeline._add(replay.KIND_EFFECT, _expr_label(node.get("acquire")), None,
                          detail={"origin": origin, "slot": slot,
                                  "undo": _expr_label(node.get("undo"))})
        elif step == "emit":
            timeline._add(replay.KIND_EMISSION, _expr_label(node.get("expr")), None,
                          detail={"origin": origin, "slot": slot,
                                  "compensate": _expr_label(node.get("compensate"))
                                  if node.get("compensate") is not None else None},
                          note="an emission is a one-way boundary crossing")
        elif step == "await":
            timeline._add(replay.KIND_BOUNDARY, "await", None,
                          detail={"origin": origin, "slot": slot})
        elif step == "if":
            # issue #3339: a bracket registers under an `if` arm, so the arms'
            # steps are part of what a generation records. They are read in
            # source order, so a bracket that moves into or out of an arm
            # still shows as a step that appeared or went away.
            _walk_steps(node.get("then"), timeline, replay, origin, slot)
            _walk_steps(node.get("else"), timeline, replay, origin, slot)
        elif step == "provide":
            key = node.get("name")
            timeline._add(replay.KIND_PROVISION, f"provide {key}: {node.get('service')}",
                          key, detail={"origin": origin, "slot": slot})
            for index, method in enumerate(node.get("methods") or []):
                _walk_steps(method.get("body"), timeline, replay,
                            f"{origin}:{key}.{method.get('name')}", index)


def slice_timeline(ir: dict, provider: str):
    """The recorded world of a slice's provider, as a `replay.Timeline`. Reads
    the provider component's IR body in source order; no runtime is required —
    the timeline is the ordered account of what the generation *would* record,
    which is exactly what two generations are compared on."""
    replay = replay_module()
    comp = next((c for c in ir.get("components") or []
                 if c.get("name") == provider), None)
    if comp is None:
        raise RevlError("<canary>", 0,
                        f"provider {provider!r} is not a component of this generation")
    timeline = replay.Timeline(provider)
    _walk_steps(comp.get("body"), timeline, replay, provider)
    return timeline


def compare_timelines(baseline, candidate) -> dict:
    """Attribute divergence between two recorded worlds. Walks both step lists
    in lock-step and reports the first index whose compared key differs — or a
    length mismatch — as the divergence, in the terms the replay engine uses.
    A clean comparison (`diverged: False`) is the evidence to promote.

    The key is `_step_key`: the step's `(kind, label)`, the inverse it records,
    and the entry point it is reached from. A candidate that acquires exactly
    what the baseline acquires and then takes back something else has diverged —
    the inverse is behaviour, it is what a promote hands to teardown, and it was
    already in the recorded world, so comparing only `(kind, label)` reported a
    changed rollback as an identical generation and recommended the promote. A
    candidate that records the same steps from a DIFFERENT method has diverged
    too: the flat step list is unchanged, so comparing the list alone reported a
    step relocated from the write path to the read path as an identical
    generation and recommended the promote.
    """
    b_steps, c_steps = baseline.steps, candidate.steps
    for i in range(min(len(b_steps), len(c_steps))):
        b, c = b_steps[i], c_steps[i]
        b_key, c_key = _step_key(b), _step_key(c)
        if b_key == c_key:
            continue
        field = next(name for name, bv, cv
                     in zip(COMPARED_FIELDS, b_key, c_key) if bv != cv)
        idx = COMPARED_FIELDS.index(field)
        reason = (f"step {i} diverges on `{field}`: baseline "
                  f"`{b.kind} {b.label}` vs candidate `{c.kind} {c.label}`")
        if field in _INVERSE_FIELDS:
            reason += (f" — the same recorded step with a different "
                       f"{_INVERSE_FIELDS[field]}: `{b_key[idx]}` vs "
                       f"`{c_key[idx]}`")
        elif field == "slot":
            reason += (f" — the same recorded step reached from a different "
                       f"entry point ({_slot_label(b_key[idx])} vs "
                       f"{_slot_label(c_key[idx])}): a step reached from `get` "
                       f"runs when a consumer reads, the same step reached "
                       f"from `set` runs when a consumer writes")
        return {
            "diverged": True,
            "atIndex": i,
            "field": field,
            "baseline": {"kind": b.kind, "label": b.label, field: b_key[idx]},
            "candidate": {"kind": c.kind, "label": c.label, field: c_key[idx]},
            "reason": reason,
        }
    if len(b_steps) != len(c_steps):
        longer, idx = ("candidate", len(b_steps)) if len(c_steps) > len(b_steps) \
            else ("baseline", len(c_steps))
        extra = (c_steps if longer == "candidate" else b_steps)[idx]
        return {
            "diverged": True,
            "atIndex": idx,
            "field": "length",
            "baseline": None if longer == "candidate" else {"kind": extra.kind, "label": extra.label},
            "candidate": {"kind": extra.kind, "label": extra.label} if longer == "candidate" else None,
            "reason": f"the {longer} generation records an extra step at index "
                      f"{idx}: `{extra.kind} {extra.label}` (the generations "
                      f"differ in length — a behavioural change)",
        }
    return {"diverged": False, "reason": "the two recorded worlds are identical "
                                         "step-for-step — no divergence to attribute"}


# ------------------------------------------------------ revert (derived LIFO)

def revert(ir: dict, realm: str, *, prove_residue: bool = True) -> dict:
    """The revert half: the derived LIFO teardown of the canary slice, with the
    residue and survivors proof. Reuses `erase_report.build_report` verbatim —
    the runtime R4 no-residue proof plus the EXACT `survivors` set that proves
    the other N-1 tenants keep every provision (G2). Not a redeploy: the slice
    unwinds through the accumulator it built."""
    from ..erase_report import build_report  # noqa: PLC0415 — read-only reuse
    report = build_report(ir, realm, prove_residue=prove_residue)
    if not report.get("ok"):
        return {"ok": False, "error": report.get("error"),
                "knownRealms": report.get("knownRealms")}
    others = report["otherRealmsUntouched"]
    residue = report["inProcessStateGone"]["noResidueProof"]
    return {
        "ok": True,
        "realm": realm,
        "withdrawnComponents": others["withdrawnComponents"],
        "survivors": others["survivors"],
        "breached": others["breached"],
        "untouched": others["untouched"],
        "residueProof": residue,
        "guarantee": others["guarantee"],
        "mechanism": "derived LIFO teardown of the slice's accumulator (G7) — "
                     "the same unwind a swap tears the old provider down with, "
                     "scoped to the realm. Reused from erase_report, not "
                     "re-derived.",
    }


# ------------------------------------------- the authority precondition (543)

#: Which authority axis each of `audit_diff`'s drift buckets belongs to.
#:
#: Written bucket-first, and the axis set comes from
#: `promotion_barrier.AUTHORITY_AXES` rather than being spelled again here
#: (issue #1332). A canary's authority verdict is then readable by the other
#: promotion paths in the tree instead of being a private vocabulary that
#: happens to agree today. An axis added to the barrier and given no bucket
#: here is ABSENT from the derived table below, so `authority_diff` reports it
#: as UNMEASURED and `judge_authority` refuses on it. That is the direction the
#: barrier requires: an axis nobody compared is not an axis that came back
#: empty, and the derivation must not turn the first into the second.
_BUCKET_AXIS = {
    "host_added": "capability",
    "scope_widened": "capability",
    "backends_added": "capability",
    "bodies_replaced": "capability",
    "secret_added": "capability",
    "env_added": "capability",
    "emit_added": "taint",
    "taint_added": "taint",
    "declassify_added": "taint",
    "reach_weakened": "realm",
    "cardinality_widened": "budget",
    "retention_added": "retention",
}

#: The unknown direction is the one that has to red. A bucket labelled with an
#: axis the barrier does not know would otherwise vanish from every axis of the
#: diff, and an authority nobody measured reads as an authority that did not
#: move. That is the fail-open shape the barrier exists to refuse, so it is an
#: import-time failure rather than a silent drop.
_UNKNOWN_AXES = sorted(set(_BUCKET_AXIS.values()) - set(AUTHORITY_AXES))
if _UNKNOWN_AXES:
    raise RuntimeError(
        "canary: drift bucket(s) labelled with an axis "
        f"`promotion_barrier.AUTHORITY_AXES` does not carry: {_UNKNOWN_AXES}")

#: Which drift bucket each `audit_diff.crossings` token kind lands in, keyed
#: by the token's prefix (issue #3206). Every kind `crossings` emits is
#: claimed here, because a kind no bucket claimed was dropped before this
#: table existed: a newly routed `taint:`, a new `declassify:`, a new
#: `secret:` binding and a new or loosened `env:` contract all read as "no
#: widening" while `revl audit --diff` reported one on the same pair.
_CROSSING_BUCKET = {
    "host": "host_added",
    "emit": "emit_added",
    "taint": "taint_added",
    "declassify": "declassify_added",
    "secret": "secret_added",
    "env": "env_added",
}

#: An added crossing token whose prefix `_CROSSING_BUCKET` does not claim. A
#: future token kind carries some authority nobody mapped, and which axis it
#: belongs to is exactly what is unknown, so it is counted on EVERY axis
#: rather than on a guessed neighbour or on none. That reads as moved
#: everywhere, which is the fail-closed direction.
_UNCLAIMED_BUCKET = "unclaimed_added"

_UNBUCKETED = sorted(set(_CROSSING_BUCKET.values()) - set(_BUCKET_AXIS))
if _UNBUCKETED:
    raise RuntimeError(
        "canary: crossing bucket(s) with no authority axis: "
        f"{_UNBUCKETED}")

_AXIS_OF_BUCKET = {
    axis: tuple(b for b, a in _BUCKET_AXIS.items() if a == axis)
    for axis in AUTHORITY_AXES
    if axis in set(_BUCKET_AXIS.values())
}


def _retention_added(prev: dict, new: dict) -> list:
    """Retention rows in `new` and not in `prev`, as stable tokens.

    `resources.retention_surface` is one row per declared position where a
    resource handle leaves revl's sight, sorted so the surface is diffable
    (its own words). `audit_diff` reports the surface and compares no two of
    them, so this is the additions-only read, in the direction every other
    bucket takes: a new position where a handle escapes is a retention
    authority gained, and a position that disappeared gave one up.
    """
    def _tokens(audit):
        out = set()
        for row in audit.get("retention") or []:
            if not isinstance(row, dict):
                continue
            out.add("retention:{}:{}:{}:{}".format(
                row.get("kind"), row.get("callee"), row.get("param"),
                row.get("resource")))
        return out

    return sorted(_tokens(new) - _tokens(prev))


def _crossing_buckets(added) -> dict:
    """The added crossing tokens, sorted into their drift buckets by prefix.

    Every bucket `_CROSSING_BUCKET` names is present, empty or not, and a token
    whose prefix none of them claims goes to `_UNCLAIMED_BUCKET` instead of
    being dropped (issue #3206).
    """
    out = {bucket: [] for bucket in _CROSSING_BUCKET.values()}
    out[_UNCLAIMED_BUCKET] = []
    for token in sorted(added):
        prefix = token.partition(":")[0] if isinstance(token, str) else None
        out[_CROSSING_BUCKET.get(prefix, _UNCLAIMED_BUCKET)].append(token)
    return out


def _env_bound_narrower(old, new) -> bool:
    """Whether every value the `new` contract bound admits, the `old` one
    admitted too, so the field's authority only shrank (issue #3206).

    Three shapes are provable and nothing else is, so anything else (a bound
    of another kind, `under` to `in`, `in` to `under`, a bound removed) reads
    as not narrower, which keeps the token an added widening:

      * `*` (unbounded) to any bound: an unbounded field admits every value;
      * `under=p` to `under=q`: `q` is admitted by `p` under the same lexical
        check the boot preflight applies to an injected value
        (`run._under_violation`: path SEGMENTS, never a string prefix, so
        `/a/bc` is not inside `/a/b`, and a `..` segment is refused). Anything
        inside `q` is then inside `p`;
      * `in=S` to `in=S'`: every value of `S'` is in `S`, by the same
        membership test the preflight makes.
    """
    if not new:
        return False
    if not old:
        return True
    kind = old.get("kind")
    if kind != new.get("kind"):
        return False
    if kind == "under":
        from ..run import _under_violation  # noqa: PLC0415 - the one enforcer
        p, q = old.get("prefix"), new.get("prefix")
        return (isinstance(p, str) and bool(p)
                and _under_violation(q, p) is None)
    if kind == "in":
        old_values = old.get("values") or []
        new_values = new.get("values") or []
        return bool(new_values) and all(v in old_values for v in new_values)
    return False


def _env_narrowed(prev: dict, new: dict, delta: dict) -> set:
    """The added `env:` tokens that only tightened a field's bound.

    `audit_diff.crossings` fingerprints a contract field's bound into its
    token, so a tightened bound shows up as one added `env:N:B'` paired with
    one removed `env:N:B`. Read alone the added token is a widening, and
    canary has no accept path, so hardening a bound could never promote. Each
    added token is paired with the field's row on both sides (the structured
    bound, not a re-parse of the token, whose `in=` join escapes `|` and `\`),
    and dropped from the added set only when exactly one row
    names the field on each side, the two rows agree on everything but the
    bound (type, secrecy, requiredness), the old token is among the removed
    ones, and `_env_bound_narrower` proves the new bound narrower. Anything else
    stays an added widening.
    """
    from ..audit_diff import _bound_token  # noqa: PLC0415 - read-only reuse

    def _rows(audit):
        out: dict = {}
        for row in (audit.get("env") or {}).get("fields") or []:
            out.setdefault(row.get("name"), []).append(row)
        return out

    removed = set(delta.get("removed") or [])
    prev_rows, new_rows = _rows(prev), _rows(new)
    narrowed = set()
    for token in delta.get("added") or []:
        if not (isinstance(token, str) and token.startswith("env:")):
            continue
        name = token.split(":", 2)[1]
        before, after = prev_rows.get(name) or [], new_rows.get(name) or []
        if len(before) != 1 or len(after) != 1:
            continue
        # the bound is the ONLY thing allowed to move: a type change (`Int`
        # to `Float` or `Bool` widens what passes the same `in` test) or a
        # field ceasing to be a `Secret` rides in the same token otherwise
        if ({k: v for k, v in before[0].items() if k != "bound"}
                != {k: v for k, v in after[0].items() if k != "bound"}):
            continue
        old_bound, new_bound = before[0].get("bound"), after[0].get("bound")
        if token != f"env:{name}:{_bound_token(new_bound)}":
            continue
        if f"env:{name}:{_bound_token(old_bound)}" not in removed:
            continue
        if _env_bound_narrower(old_bound, new_bound):
            narrowed.add(token)
    return narrowed


def authority_diff(running_ir: dict, candidate_ir: dict) -> dict:
    """The authority diff between two generations, per
    `promotion_barrier.AUTHORITY_AXES`.

    Every number here comes from `src/revl/audit_diff.py`, the tree's existing
    authority-drift gate, in the same way `promote_admission` reuses
    `placement.swap_admission` rather than writing a second admission check.
    The buckets map onto the axes as follows:

      capability   a new `host:` crossing, a new `secret:` binding, a new
                   `env:` contract field or one whose bound is not provably
                   narrower, a widened per-emission capability scope, or a
                   host body appearing on a backend it was not on
      taint        a new `emit:` crossing, which is a new boundary edge out,
                   a new `taint:` crossing (an untrusted origin newly
                   reaching an emission), or a new `declassify:` (an added
                   `endorse`)
      realm        a reach bound that loosened or moved (`confined(T)` to
                   `unconfined`, or to a different bound)
      budget       a per-capability emission ceiling that widened, including
                   a bounded count becoming `unbounded`
      retention    a new declared position where a resource handle leaves
                   revl's sight (`resources.retention_surface`)

    An added crossing token of a kind none of these claims is counted on
    every axis, so a token kind added to `audit_diff.crossings` later fails
    closed until it is mapped (issue #3206). A tightened `env:` bound is not
    an addition: `_env_narrowed` pairs it with the token it replaced and drops
    it when the new bound is provably narrower, so hardening a contract still
    promotes.

    All five axes of `promotion_barrier.AUTHORITY_AXES` are measured, and the
    return says which: an axis this function could not compare would be named
    in `unmeasured`, and `judge_authority` refuses on `unmeasured` exactly as
    it refuses on a non-empty axis. An axis nobody compared is not an axis that
    came back empty, and keeping those two apart is what the barrier is for.
    """
    from ..audit_diff import (  # noqa: PLC0415 - read-only reuse
        audit_report, diff_backends, diff_bodies, diff_capability_scopes,
        diff_cardinality, diff_crossings)

    prev, new = audit_report(running_ir), audit_report(candidate_ir)
    delta = diff_crossings(prev, new)
    narrowed = _env_narrowed(prev, new, delta)
    buckets = _crossing_buckets(t for t in delta["added"] if t not in narrowed)
    buckets.update({
        "reach_weakened": list(delta["reach_weakened"]),
        "scope_widened": list(diff_capability_scopes(prev, new)["scope_widened"]),
        "backends_added": list(diff_backends(prev, new)["backends_added"]),
        "bodies_replaced": list(diff_bodies(prev, new)["bodies_replaced"]),
        "cardinality_widened": list(
            diff_cardinality(prev, new)["cardinality_widened"]),
        "retention_added": _retention_added(prev, new),
    })
    unclaimed = buckets[_UNCLAIMED_BUCKET]
    diff = {axis: sorted([t for bucket in names for t in buckets[bucket]]
                         + unclaimed)
            for axis, names in _AXIS_OF_BUCKET.items()}
    unmeasured = sorted(set(AUTHORITY_AXES) - set(diff))
    return {"diff": diff, "unmeasured": unmeasured, "buckets": buckets,
            "gate": "src/revl/audit_diff.py (the G8 boundary surface) plus "
                    "resources.retention_surface"}


def judge_authority(running_ir: dict, candidate_ir: dict) -> dict:
    """The canary's authority precondition. Item 543, issue #1222.

    A canary serves a designated slice and compares the two generations'
    recorded worlds. That comparison is an account of the paths the slice's
    own provider takes, and capability reach and taint edges are STATIC
    properties of the program, so the rare path that widens them is exactly the
    one the slice does not exhibit. `run_canary` therefore asks this question
    BEFORE it forms a recommendation, and the recommendation it forms when the
    answer is "widened" does not depend on the divergence comparison at all.

    Fail-closed. A generation whose audit cannot be built has not been shown to
    keep its authority, so it is refused rather than compared.
    """
    from ..promotion_barrier import authority_moved  # noqa: PLC0415

    try:
        measured = authority_diff(running_ir, candidate_ir)
    except Exception as error:  # noqa: BLE001 - fail-closed, never fail-open
        return {
            "ok": False, "widened": True, "moved": ["capability", "taint"],
            "unmeasured": ["budget", "capability", "realm", "retention", "taint"],
            "link": "authority-unmeasured",
            "reason": f"the authority diff could not be built "
                      f"({type(error).__name__}: {error}), so the candidate has "
                      f"not been shown to keep the incumbent's authority. An "
                      f"unmeasured axis is refused, never read as empty",
        }
    # The fail-closed reading, over the CANONICAL axis set and not over the
    # keys this function happened to produce. An axis missing from the diff is
    # therefore `moved`, which is the point: a gate that walked only its own
    # keys could never notice that it had stopped measuring one.
    moved, why = authority_moved(measured["diff"])
    if not moved:
        return {"ok": True, "widened": False, "moved": [],
                "unmeasured": measured["unmeasured"], "diff": measured["diff"],
                "gate": measured["gate"],
                "reason": "the G8 boundary surface is unchanged on every axis "
                          "this gate measures"}
    named = "; ".join(f"{axis}: {', '.join(measured['diff'][axis])}"
                      for axis in moved if measured["diff"][axis])
    return {
        "ok": False, "widened": True, "moved": moved,
        "unmeasured": measured["unmeasured"], "diff": measured["diff"],
        "gate": measured["gate"],
        "link": "authority-widened",
        "reason": f"the candidate widens authority on {', '.join(moved)} "
                  f"({named or why}). Capability reach and taint edges are "
                  f"static properties of the program and a canary measures the "
                  f"paths its slice happens to take, so no divergence result, "
                  f"however clean, is evidence about the path that widens "
                  f"reach. The slice may not be promoted on it (item 543, "
                  f"issue #1222)",
    }


# ------------------------------------------------------ promote (= swap)

def promote_admission(files, running_ir: dict, remainder_providers: dict,
                      backend: str) -> dict:
    """Promote = item 23's swap, for the remainder. For each sibling realm's
    provider, run the *same* admission gate a hot-swap runs
    (`placement.swap_admission`) against the running composition. Reports
    whether each remainder provider is admissible; execution is left to
    `revl swap` (the canary decides, swap acts)."""
    verdicts = []
    admissible = True
    for realm, served in sorted(remainder_providers.items()):
        for _key, provider in sorted(served.items()):
            candidate, error = swap_admission(files, running_ir, provider, backend)
            ok = candidate is not None
            admissible = admissible and ok
            verdicts.append({"realm": realm, "provider": provider,
                             "admissible": ok, "diagnostic": error})
    return {
        "admissible": admissible,
        "backend": backend,
        "verdicts": verdicts,
        "note": "promote is `revl swap <provider> --to <backend>` for each "
                "remainder provider — this reports the swap admission gate's "
                "verdict; it does not cut over.",
    }


# --------------------------------------------------------------- entry point

def run_canary(running_ir: dict, candidate_files=None, candidate_source=None,
               *, realm: str, provider: str | None = None,
               promote_to: str | None = None, prove_residue: bool = True,
               over_the_transport: bool = True) -> dict:
    """The composed canary verdict for one slice.

    `running_ir` is the baseline composition. The candidate (source or files)
    is the successor generation of the slice's provider, admitted against the
    running manifest with `replacing=(provider,)` — the same gate a swap uses.
    Returns the divergence attribution, the revert proof (survivors +
    residue), and, when `promote_to` is given, the promote admission verdict.

    `over_the_transport=False` says the candidate is the OPERATOR'S OWN — `revl
    canary` on the CLI, where the human running the command is the author. See
    `server.compile_under_authoring`.
    """
    try:
        slice_ = select_slice(running_ir, realm)
    except RevlError as error:
        return {"ok": False, "kind": CANARY_KIND, "schema_version": CANARY_VERSION,
                "error": str(error)}

    provider = provider or slice_.provider
    if provider is None:
        return {"ok": False, "kind": CANARY_KIND, "schema_version": CANARY_VERSION,
                "error": f"realm {realm!r} is served by several providers "
                         f"({', '.join(sorted(set(slice_.providers.values())))}); "
                         f"name the one to canary with `provider`",
                "providers": slice_.providers}

    # admit the candidate against the running composition (promote gate's twin)
    if candidate_source is None and not candidate_files:
        return {"ok": False, "kind": CANARY_KIND, "schema_version": CANARY_VERSION,
                "realm": realm, "provider": provider, "admitted": False,
                "error": "provide the candidate generation as `candidate` "
                         "(inline source) or `candidateFiles` (paths)"}
    try:
        # through the one compiler door for agent-supplied source, so a
        # candidate the authoring trust refuses is refused here too rather
        # than admitted-and-compared by a sibling verb
        from .server import compile_under_authoring  # noqa: PLC0415 — cycle
        candidate_ir = compile_under_authoring(
            candidate_source, list(candidate_files or []),
            manifest=running_ir, replacing=(provider,),
            over_the_transport=over_the_transport)
    except RevlError as error:
        return {"ok": False, "kind": CANARY_KIND, "schema_version": CANARY_VERSION,
                "realm": realm, "provider": provider,
                "admitted": False,
                "error": f"candidate refused by the admission gate: {error}"}

    # ------------------------------------------------------------- BARRIER
    # Item 543 (issue #1222). The authority diff gates ENTRY to the comparison
    # rather than being weighed beside it, so this runs BEFORE the timelines
    # are built and the refusal below returns before `divergence` exists. A
    # widened candidate's divergence result is not weighed against anything
    # here and is not reported as reassurance: it is never computed.
    authority = judge_authority(running_ir, candidate_ir)
    if not authority["ok"]:
        return {
            "ok": True, "kind": CANARY_KIND, "schema_version": CANARY_VERSION,
            "realm": realm, "provider": provider, "admitted": True,
            "slice": {
                "providers": slice_.providers,
                "members": slice_.members,
                "remainderRealms": slice_.remainder_realms,
            },
            "authority": authority,
            "divergenceRead": False,
            "recommendation": "refuse",
            "rationale": authority["reason"],
        }

    baseline_tl = slice_timeline(running_ir, provider)
    candidate_tl = slice_timeline(candidate_ir, provider)
    divergence = compare_timelines(baseline_tl, candidate_tl)
    divergence["attribution"] = {"component": provider, "realm": realm}

    revert_report = revert(running_ir, realm, prove_residue=prove_residue)

    promote = None
    if promote_to is not None and candidate_files:
        promote = promote_admission(candidate_files, running_ir,
                                    slice_.remainder_providers, promote_to)

    # the verdict: divergence -> revert (and the revert proves it is clean);
    # a clean comparison -> promote is the recommendation.
    if divergence["diverged"]:
        recommendation = "revert"
        rationale = ("the candidate's recorded world diverges from the "
                     "baseline's on the slice — revert the slice (the other "
                     "tenants are provably untouched)")
    else:
        recommendation = "promote"
        rationale = ("no divergence on the slice — promote by swapping the "
                     "remainder to the candidate generation")

    return {
        "ok": True,
        "kind": CANARY_KIND,
        "schema_version": CANARY_VERSION,
        "realm": realm,
        "provider": provider,
        "admitted": True,
        "slice": {
            "providers": slice_.providers,
            "members": slice_.members,
            "remainderRealms": slice_.remainder_realms,
        },
        "authority": authority,
        "divergenceRead": True,
        "divergence": divergence,
        "revert": revert_report,
        "promote": promote,
        "recommendation": recommendation,
        "rationale": rationale,
        "guarantee": replay_module().GUARANTEE,
    }


# --------------------------------------------------------------- rendering

def render(report: dict) -> str:
    """Human view of the canary verdict — divergence attributed to a site, the
    revert's survivors and residue, the promote verdict."""
    if not report.get("ok"):
        lines = [f"canary: {report.get('error')}"]
        if report.get("knownRealms"):
            lines.append("  known realms: " + ", ".join(report["knownRealms"]))
        return "\n".join(lines)

    out = [
        f"CANARY — slice `{report['realm']}` (provider {report['provider']})",
        f"  {report['kind']} v{report['schema_version']}",
        "",
    ]
    members = report["slice"]["members"]
    out.append("  slice members: " + ", ".join(members))
    rem = report["slice"]["remainderRealms"]
    out.append("  remainder realms (promote swaps these): "
               + (", ".join(rem) or "none"))

    auth = report.get("authority") or {}
    out.append("")
    if not auth.get("ok", True):
        # The barrier's own rendering. There is no divergence line because
        # there is no divergence result: the comparison was never run, and the
        # report says so rather than leaving a reader to infer it.
        out.append(f"  [AUTHORITY WIDENED] on {', '.join(auth.get('moved') or [])}")
        for axis in auth.get("moved") or []:
            for token in (auth.get("diff") or {}).get(axis) or []:
                out.append(f"      + {axis}: {token}")
        out.append(f"      {auth.get('reason')}")
        out.append("")
        out.append("  [DIVERGENCE] not read. The authority diff is a "
                   "precondition of the comparison, not a stage beside it, so "
                   "no measured result was consulted (item 543, issue #1222).")
        out.append("")
        out.append("  RECOMMENDATION: refuse")
        return "\n".join(out)

    div = report["divergence"]
    out.append("")
    if div["diverged"]:
        out.append(f"  [DIVERGENCE] at step {div['atIndex']} — "
                   f"{div['attribution']['component']} in realm "
                   f"`{div['attribution']['realm']}`")
        out.append(f"      {div['reason']}")
    else:
        out.append("  [NO DIVERGENCE] the two recorded worlds are identical")

    rev = report["revert"]
    out.append("")
    out.append("  [REVERT] derived LIFO teardown of the slice")
    if rev.get("ok"):
        verdict = "PROVEN untouched" if rev["untouched"] \
            else f"BREACHED — {', '.join(rev['breached'])}"
        out.append(f"      other tenants: {verdict}")
        out.append("      survivors (keep every provision): "
                   + (", ".join(rev["survivors"]) or "none"))
        residue = rev["residueProof"]
        if residue.get("available"):
            out.append("      runtime residue (R4): "
                       + ("no residue" if residue["proven"] else "RESIDUE LEFT"))
        else:
            out.append(f"      runtime residue (R4): not run — {residue.get('reason')}")
    else:
        out.append(f"      error: {rev.get('error')}")

    if report.get("promote"):
        prom = report["promote"]
        out.append("")
        verdict = "ADMISSIBLE" if prom["admissible"] else "REFUSED"
        out.append(f"  [PROMOTE = swap --to {prom['backend']}] {verdict}")
        for v in prom["verdicts"]:
            mark = "ok  " if v["admissible"] else "FAIL"
            line = f"      {mark} {v['provider']} (realm {v['realm']})"
            if v["diagnostic"]:
                line += f" — {v['diagnostic']}"
            out.append(line)

    out.append("")
    out.append(f"  => recommendation: {report['recommendation'].upper()} — "
               f"{report['rationale']}")
    return "\n".join(out)

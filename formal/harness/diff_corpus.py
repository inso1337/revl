"""Differential harness: the formal models vs the extracted corpus + checker.

Pipeline (formal/STATUS.md, "differential oracle"):

1. parse every .rvl in the corpus with revl's real parser (`revl.parser`);
2. extract FACTS, not verdicts. The manifest facts (component requires /
   provides, require-binding -> service, provide-key -> service) and the
   marker facts (per-statement classification, and a call fact carrying its
   marker context) are joined by a REACHABILITY model of the bodies the
   marker rule alone cannot see:

     - a service method's emission bound (plain / any / scoped, plus the
       scoped declaration's entries) — the upper bound a provider may not
       exceed;
     - a provide method's REACH: the canonical capabilities its body
       crosses, resolved through require bindings, spawn handles
       (`w.task.run` reads the child's `task` provision), emission externs
       and the transitively-emitting named functions;
     - a component's activation emit-step surface, the capabilities its
       `requires` bindings grant it, and its activation-body spawn edges;
     - a config field's declared TYPE, decomposed into the nodes it
       reaches and each node's data classification. That one is not
       about a crossing at all: the G4 guarantee also forbids a config
       field whose type can carry a live callable or a capability (item
       378), and with no type-shape fact the model could not see such a
       refusal at all (issue 1161).

   That is what lets the shaped model see a provider exceeding its
   declaration and a spawn widening a child's authority, not just a missing
   `emit` marker.
2b. for G7 the facts are of a different kind, and the reference is a RUN.
   A teardown disposition is a property of an execution, not of a
   manifest, so the corpus is an enumerated set of activation scenarios —
   one activation's LIFO stack (the three entry kinds, registered through
   the reference's five seams) and the verdict it unwound under — and the
   reference side DRIVES `backends/python/runtime.py` over each of them,
   reading each entry's fate off the runtime's own state rather than
   recomputing it. See `teardown_scenarios` / `teardown_observation`, and
   `teardown_coverage` for the non-vacuity ratchet that keeps the row
   from agreeing over shapes the corpus never reaches.
2c. the IR rows (issue #2739) read a document rather than a program. `JR`
   facts are the `provides` and sparse `isolate` columns of the IR a file
   LOWERS to (`revl.compiler.compile_files`, the door `checker_code` uses),
   the fields the backends consume, and whether the document's own
   `manifest.templates` names each component. The model decides
   `RevL.G2.IRDisjoint` over the document's static composition, G2 stated on
   the document rather than on the AST the `V` row reads, and the `IRS` row
   decides that the document's slots are a permutation of the composition's,
   the hypothesis `RevL.G2.source_linkOK_ir_disjoint` takes beside `LinkOK`.
   A lowering that drops or moves a realm is then a gate failure
   (`ir_alignment`), not something a backend discovers at run time, and a
   file the checker accepts that produces no `JR` row is one too.

3. compute reference verdicts here AND run the Lean oracle
   (`formal/harness/Oracle.lean`) over the same TSV, then diff them. This
   is the HARD gate, and since item 418 step 6 the two sides are no longer
   two hand-written restatements of the same understanding:

     - the LEAN side `decide`s the PROVED model — `RevL.Manifest`'s
       `ProvidesDisjoint` / `RequiresClosed` / `LinkOK` over its
       `(key, realm)` slots, and `RevL.CapCeilings.Attenuates` over the
       proved `Covers`/`budgetOf` development. Change an L0 definition and
       the verdicts move;
     - the PYTHON side calls the SHIPPED checker's own algebra
       (`src/revl/cap_order.parse_cap` / `covers` / `split_ceilings`) and
       the real parser, and computes nothing about capabilities itself.

   A mismatch is therefore drift between the machine-checked model and
   what revl actually does, and it fails `make formal`.
4. report checker alignment: compile each file with the real checker
   (`revl.compiler.compile_files`, the path the CLI takes, so a `use`
   resolves) and compare its refusal codes against the formal verdicts.
   Every DISAGREEING bucket is a gate failure (`FATAL_BUCKETS`): the
   `missed-*` ones because the checker refusing where the model sees
   nothing is the model being weaker than what revl enforces, and
   `formal-strict` / `formal-found-other` because the model refusing what
   revl accepts, or for a reason revl does not give, is a claim about a
   different language than the one that ships (issue #1169). The
   `out-of-fragment-G5` and `out-of-fragment-G6` buckets record an ABSENCE,
   which cannot disagree with anything, so they are gated on MEMBERSHIP
   instead: `formal/out_of_fragment_ledger/` holds one record per file in
   each, shrinks only, and a file joining one without a record fails the
   gate (`--show-ledger` prints it). Only `agree-*` and the generic `out-of-fragment` are purely
   informational.
5. render those buckets into `formal/STATUS.md` between the
   `GENERATED alignment` markers, and fail the gate when the checked-in
   block is not what this run produced. The document's "0 formal-strict"
   is then this run's own output rather than a sentence somebody typed.
   The block names the files in every failing or ratcheted bucket and
   stores no count that moves with the corpus (issue #1768); the census
   totals are printed by the run.

Nothing is skipped. A parse-time REFUSAL is a verdict (revl rejecting the
file IS the answer) and is carried through as an `X` row; a parsed file
with no component has no composition to model and is named in the
`no-manifest` report rather than dropped from every count.
"""

import contextlib
import dataclasses
import inspect
import itertools
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

REPO = Path(__file__).resolve().parents[2]
FORMAL = Path(__file__).resolve().parents[1]
CORPUS_DIRS = ("examples", "tck", "tests")

sys.path.insert(0, str(REPO / "src"))
# The G7 row RUNS the reference runtime rather than reading a manifest, so the
# python backend's module directory joins the path exactly as the runtime's own
# suites (`tests/test_estop_443.py`) put it there.
sys.path.insert(0, str(REPO / "backends" / "python"))

from revl import cap_order
from revl import lower  # the lowering walk, observed (issue #2744)
from revl import recovery
from revl import taint  # the shipped walk, observed (issue #2108)
from revl import ui_family  # the shipped computer-use reversibility registry
from revl._paths import stdlib_root
from revl.compiler import compile_files
from revl.diagnostics import classify
from revl.errors import RevlError
# The shipped cardinality analysis (item 260, issue #2743), whose report is
# the CARD row's right-hand side. Nothing else is imported from it: the
# reference rebuilds the crossing command and derives the retry multiplier
# and the arrow-binding shape from the IR itself (`_card_retry`,
# `_card_arrow_names`), so a change to the checker's arithmetic or to its
# helpers is a CARD finding and not a silent agreement.
from revl.cardinality import cardinality
from revl.typecheck import _HOST_ACQUIRE_VERBS  # the shipped acquire-verb table
from revl.typecheck import parse_type  # the shipped type-head splitter
# The config-is-data tables (item 378), imported rather than restated: the
# classification a `CN` node carries is the SHIPPED checker's, so the harness
# cannot drift from it by spelling a head into the wrong bucket.
from revl.typecheck import (
    _CONFIG_DATA_CONTAINERS,
    _CONFIG_DATA_SCALARS,
    _CONFIG_ERASED,
    FN_HEAD,
    _HOST_RESULT_SIG,
    _is_type_expression,
    structural_fields,
)
from revl.taint import strip_qualifiers  # the shipped qualifier normalization
# The prefix `Retained[T, P]` seeds its origin with (item 472), imported rather
# than respelled: the G9 coverage row maps a seeded origin back to the
# qualifier spelling, and a policy origin it does not recognise is a fatal
# `missed-G9-coverage-observation` instead of a silent agreement.
from revl.retention import ORIGIN_PREFIX
from revl.wal import WAL_GUARANTEE, WAL_VERSION
# The approval floor's two pieces of algebra (item 246), imported rather than
# restated: the scope an `Approval[C]` type carries, and whether a scope
# covers a token. The reference's `AP` verdicts are the shipped ones.
from revl.lower import _approval_covers, _approval_scope_of
# The host families the checker resolves by name, for the G1 row (#1807).
from revl.lower import _HOST_CALLABLES
import runtime as _rt  # backends/python/runtime.py — the reference teardown
from revl.parser import (
    ComponentDecl,
    EffectStmt,
    EmitExpr,
    EmitStmt,
    ExprArrow,
    ExprBlockArm,
    ExprCall,
    ExprField,
    ExprIf,
    ExprIndex,
    ExprList,
    ExprLit,
    ExprMatch,
    ExprRecord,
    ExprVar,
    HandoffStmt,
    IsolateStmt,
    LetApprovalStmt,
    LetEffect,
    LetStmt,
    ModelRouteStmt,
    Parser,
    ProvideStmt,
    RouteStmt,
    SpawnExpr,
    StreamIterStmt,
    TimerStmt,
)



def corpus_files() -> list[Path]:
    out: list[Path] = []
    for d in CORPUS_DIRS:
        root = REPO / d
        if root.is_dir():
            out.extend(sorted(root.rglob("*.rvl")))
    return out


def _route(callee: object) -> tuple[str, str] | None:
    """(root, chain) for a call callee, incl. nested field chains.

    `w.task.run(...)` parses as field(field(var w, task), run): the root is
    the outermost variable and the chain is the dotted method path joined
    right-to-left — `("w", "task.run")`. A plain dotted var callee keeps its
    single hop. Other shapes return None (not a boundary-typed receiver).
    """
    if isinstance(callee, ExprField):
        parts: list[str] = []
        cur = callee
        while isinstance(cur, ExprField):
            parts.append(cur.name)
            cur = cur.target
        if isinstance(cur, ExprVar):
            return cur.name, ".".join(reversed(parts))
        return None
    if isinstance(callee, ExprVar) and "." in callee.name:
        root, _, rest = callee.name.partition(".")
        return root, rest
    if isinstance(callee, ExprVar):
        return callee.name, ""
    return None


def _route_values(callee: object) -> tuple[str, str] | None:
    """`_route`, reading through a list element as well: `ps[0].charge(...)`
    is `("ps", "[].charge")`. Used only where a call is resolved against the
    provision aliases (`_resolve_emission`), whose list entries are keyed
    `<name>[]` (issue #1509)."""
    if isinstance(callee, ExprField):
        parts: list[str] = []
        cur = callee
        while isinstance(cur, (ExprField, ExprIndex)):
            parts.append(cur.name if isinstance(cur, ExprField) else "[]")
            cur = cur.target
        if isinstance(cur, ExprVar):
            return cur.name, ".".join(reversed(parts))
        # a receiver written in place (issue #1681): keyed by the expression,
        # which `collect_provision_aliases` resolved to the provision it holds
        return _expr_key(callee.target), callee.name
    return _route(callee)


def _expr_key(e) -> str:
    """The alias key of a receiver expression written in place."""
    return f"@expr{id(e)}"


# ---------------------------------------------------------------- caps
#
# There is NO capability grammar here (item 418 step 6). A canonical
# capability string is read by `src/revl/cap_order.parse_cap` — the checker's
# own parser, the one place the (T, P) algebra is implemented — and the
# order is `cap_order.covers`. The harness used to carry a third
# re-implementation of both; the point of the differential is to compare
# the PROVED model against the SHIPPED checker, and a private Python copy
# of the rules made the Python side a third opinion instead of the real one.

_CAP_CACHE: dict[str, cap_order.Cap] = {}


def parse_cap(s: str) -> cap_order.Cap:
    """`cap_order.parse_cap`, memoized. A malformed capability is a hard
    error: it means the exporter built a spelling the checker cannot read."""
    hit = _CAP_CACHE.get(s)
    if hit is None:
        hit = _CAP_CACHE[s] = cap_order.parse_cap(s)
    return hit


def cap_decomposition_rows(caps: "set[str]") -> list[str]:
    """Z/Y rows: the canonical caps the corpus mentions, decomposed by
    `cap_order` into the model's `(token, valuation)` shape so the Lean
    side never re-reads the grammar. A value's KIND comes from the closed
    registry's own canonicalization: a path canonicalizes to a component
    tuple, a ceiling to a base-unit int, a discrete resource to a str."""
    rows: list[str] = []
    for s in sorted(caps):
        cap = parse_cap(s)
        rows.append("\t".join(["Z", s, cap.token]))
        for name, value in cap.params:
            if isinstance(value, tuple):
                rows.append("\t".join(["Y", s, name, "path", "/".join(value)]))
            elif isinstance(value, bool):  # pragma: no cover - not a cap value
                raise SystemExit(f"differential oracle: bool cap value in {s!r}")
            elif isinstance(value, int):
                rows.append("\t".join(["Y", s, name, "ceiling", str(value)]))
            else:
                rows.append("\t".join(["Y", s, name, "discrete", str(value)]))
    return rows


def attenuation_halves(held: "set[str]", reach: "set[str]") -> "tuple[bool, bool]":
    """`RevL.CapCeilings.Attenuates` as its two halves, computed with the
    checker's own algebra: the RESOURCE fold over ceiling-stripped
    capabilities (`covers_set` empty), and the CEILING budget check —
    wherever the parent declares a budget for the child's token and
    parameter, the child must declare one too and no larger (a dropped
    ceiling is `+inf`, hence a widening).

    The halves are returned separately, not because the verdict needs them
    apart (it is their conjunction) but because `attenuation_coverage` has to
    know which half decided an edge: the formal-layer audit found the ceiling
    half agreeing VACUOUSLY over a corpus that bound no integer parameter, so
    "the W row agrees" said nothing about it (issue 210)."""
    hcaps = [parse_cap(h) for h in held]
    rcaps = [parse_cap(c) for c in reach]
    hsplit = [cap_order.split_ceilings(h) for h in hcaps]
    rsplit = [cap_order.split_ceilings(c) for c in rcaps]
    resource = not cap_order.covers_set([h for h, _ in hsplit],
                                        [c for c, _ in rsplit])
    for cap, (_stripped, ceilings) in zip(rcaps, rsplit):
        # budgetOf: the MOST GENEROUS declaration the parent holds under
        # this token for this parameter (RevL.Lemmas.budgetOf).
        budgets: dict[str, int] = {}
        for hcap, (_hs, hceils) in zip(hcaps, hsplit):
            if hcap.token != cap.token:
                continue
            for name, bound in hceils.items():
                budgets[name] = max(budgets.get(name, bound), bound)
        for name, bound in budgets.items():
            if name not in ceilings or ceilings[name] > bound:
                return resource, False
    return resource, True


def attenuates(held: "set[str]", reach: "set[str]") -> bool:
    """`RevL.CapCeilings.Attenuates`: both halves must hold."""
    resource, ceiling = attenuation_halves(held, reach)
    return resource and ceiling


#: Which half decided each spawn edge, for `attenuation_coverage`. Filled by
#: `reference_from_tsv`; never compared.
_ATTENUATION_HALVES: dict = {}


def attenuation_coverage() -> list[str]:
    """The non-vacuity ratchet for the `W` row's CEILING half (issue 210).

    The formal-layer audit's finding, verbatim: the capability-ceiling half of
    the oracle agreed **vacuously**, because no corpus file declared an integer
    parameter, so `ceilingOKB` / `RevL.Lemmas.budgetOf` — the whole `budgetOf`
    development the `attenuatesB_iff` bridge rests on — was never entered. An
    agreeing row over an unexercised shape is the same defect class as a
    byte-agreement over a corpus that never reaches the logic (item 429).

    So the corpus must EXERCISE the branch, and this says so and enforces it:

      * some edge's capabilities bind a ceiling parameter at all;
      * some edge is ADMITTED with the resource half satisfied and a real
        budget compared (`examples/budget_attenuation.rvl`, 50 <= 100);
      * some edge is REFUSED BY THE CEILING HALF ALONE — the resource fold
        finds nothing uncovered and only the budget check flags it
        (`examples/rejections/g4_spawn_widens_budget.rvl`, 1000 > 100). This
        is the clause the pre-210 corpus could not satisfy.
    """
    bound = admitted = refused = None
    for key, (resource, ceiling, has_ceiling) in _ATTENUATION_HALVES.items():
        if not has_ceiling:
            continue
        bound = bound or key
        if resource and ceiling:
            admitted = admitted or key
        if resource and not ceiling:
            refused = refused or key
    findings: list[str] = []
    for label, witness in (("any edge binds a ceiling parameter", bound),
                           ("a budget is compared and ADMITTED", admitted),
                           ("a budget is REFUSED by the ceiling half alone",
                            refused)):
        if witness is None:
            findings.append(f"attenuation coverage: NO witness that {label} — "
                            "the W row's ceiling half would agree vacuously")
    if not findings:
        print(f"attenuation coverage: {len(_ATTENUATION_HALVES)} spawn edges, "
              f"ceiling half entered; admitted={admitted[0]} refused={refused[0]}")
    return findings


# A crossing has TWO names, and they live in different namespaces. The
# exporter ships both, because the two surfaces that read a crossing disagree
# about which one names it:
#
#   * the BOUND rule (`P`) asks whether a provide method stayed inside its own
#     service's `emission[...]` declaration, and the reference names the
#     crossing there by the WIRING KEY it went through — "`Cache.put` is
#     declared `emission[db]`, but this implementation emits through `bus`"
#     (`examples/rejections/g4_capability_not_declared.rvl`). `_canon_cap`
#     below is that namespace and is right for it;
#   * the ATTENUATION fold (`W`) compares a parent's grant against a child's
#     demand ACROSS a component boundary, and two components wire the same
#     boundary under whatever key each likes. `covers` clause 1 is a boundary
#     IDENTITY test, so the fold element must be the DECLARED token — exactly
#     what `lower._cap_keyed` says, and what `_declared_cap` builds here.
#
# Spelling both sides of the attenuation fold in the key namespace is a
# LAUNDERING hole: `Supervisor requires kv: KvA` spawning
# `Leaker requires kv: KvB` reaches a different boundary under the same key,
# and the fold saw `kv` on both sides and derived no widening
# (`tests/formal_corpus/g4_spawn_widens_capability_same_key.rvl`).
# The same hole one declaration weaker: `Supervisor requires net: Net` spawning
# `Worker requires net: Kv` where NEITHER service declares a token. The key is
# not the boundary's name there either, so the element is the SERVICE
# (`lower._undeclared_cap`, item 561).
_UNDECLARED_NS = "svc:"


def _undeclared_cap(service: str) -> str:
    """`lower._undeclared_cap`: the attenuation-fold element for an emission
    that no declaration tokens (a bare `emission`, a plain or unresolvable
    service), named by the SERVICE it is declared on. It gets its OWN namespace
    so a derived spelling can never masquerade as a declared token, and two
    such boundaries compare by the declaration rather than by a consumer's
    local key."""
    return _UNDECLARED_NS + service


def _declared_cap(declared: str) -> str:
    """`lower._cap_keyed`: the attenuation-fold element for a crossing that a
    declaration DOES token. The boundary is the declared token and its
    valuation, never the local wiring key it was reached through, canonicalized
    by the checker's own parser (so `net(requests=100)` and `net(calls=100)`
    are one element and not two).

    A malformed stored spelling degrades to the unnameable `*`, fail-closed on
    both sides exactly as the bridge does: covered by nothing as a reach
    element, covering nothing but `*` as a held one."""
    try:
        return parse_cap(declared).to_str()
    except cap_order.CapError:
        return "*"


def _canon_cap(root: str, declared: str) -> str:
    """The BOUND namespace (`P` row only — see the note above): token the
    wiring key, params from the declared valuation, so a declaring
    `fs.write(path="/tmp")` crossed through key `fs` renders `fs(path="/tmp")`,
    the spelling the checker's diagnostics use. A bare declared token keeps
    the bare key."""
    oi = declared.find("(")
    return root if oi < 0 else root + declared[oi:]


def _bound_index(services_by_name: dict) -> dict[tuple[str, str], tuple[str, tuple[str, ...]]]:
    """(svc, method) -> ('plain'|'any'|'scoped', declared entries) — a
    service's emission declaration, the upper bound on a provider's reach.
    `plain` for `fn`, `any` for bare `emission`, `scoped` for `emission[...]`."""
    out: dict[tuple[str, str], tuple[str, tuple[str, ...]]] = {}
    for svc in services_by_name.values():
        for meth, md in svc.methods.items():
            if not md.emission:
                out[(svc.name, meth)] = ("plain", ())
            elif md.capabilities is None:
                out[(svc.name, meth)] = ("any", ())
            else:
                out[(svc.name, meth)] = ("scoped", tuple(md.capabilities))
    return out


#: The pseudo-service a HOST emission's `U` row names (see `_record`). The
#: oracle's `g4OK` reads a `U` row on it as a call to an emission, because the
#: exporter writes one only for a callee `_fn_emitting` put in the set.
HOST_SERVICE = "@host"

#: The marker contexts a host emission is judged in: every one but a teardown
#: slot. The checker holds the extern carrier to the marker wherever it holds a
#: service emission (issue #1437, docs/design/1437-emit-marks-every-crossing.md),
#: so a host emission in a `plain` position is refused as an unmarked service
#: emission is. (Issue #1427 had judged only the argument-list contexts.) A
#: bracket's `undo` is recorded as `undo` (see `walk_calls`) and gets no row:
#: the checker lowers it in teardown mode, and an emission there is G5's.
HOST_MARKER_CONTEXTS = ("emit", "emitarg", "emitnested", "plain")


def _fn_emitting(prog) -> set[str]:
    """Least fixed point of named functions/externs whose body (transitively)
    reaches an emission extern — the `env.emitting_fns` analog. A call to
    one of these contributes the unnameable `*` to a reach."""
    emission_externs = {e.name for e in prog.externs
                        if getattr(e, "classification", "") == "emission"}
    calls: dict[str, set[str]] = {}
    for fn in prog.fn_decls:
        found: set[str] = set()

        def walk(node: object) -> None:
            if isinstance(node, ExprCall):
                rt = _route(node.callee)
                if rt:
                    found.add(rt[0])
                for a in node.args:
                    walk(a)
                return
            if dataclasses.is_dataclass(node) and not isinstance(node, type):
                for f in dataclasses.fields(node):
                    walk(getattr(node, f.name))
                return
            if isinstance(node, (list, tuple)):
                for x in node:
                    walk(x)

        for stmt in fn.body:
            walk(stmt)
        calls[fn.name] = found
    emitting = set(emission_externs)
    changed = True
    while changed:
        changed = False
        for fn, cals in list(calls.items()):
            if fn not in emitting and cals & emitting:
                emitting.add(fn)
                changed = True
    return emitting


def _emitting_tokens(prog) -> dict[str, set[str]]:
    """`emission_analysis._emitting_capabilities` over the parser AST: name ->
    the capability TOKENS a call to it reaches.

    An `emission` or `witnessed` extern is seeded with its declared scope,
    or its own name when it declares none ("a scope replaces the name; it
    does not join it", docs/capabilities.md section 2). A module `fn`
    carries the union of what its bare-name callees reach, and a
    first-class reference to an emitting callable in its body adds `*` (the
    token no `emission[...]` list can name) beside that callable's tokens,
    exactly as the checker's `passed` channel does. The call and value
    channels are `_fn_body_calls`, the same split the `FN` row's `star`
    marker is read from.

    Two readers: the F row's bound column (`_reach_call`), which the checker
    measures against a service operation's `emission[...]` entries, and the
    approval floor's crossing tokens (`_approval_tokens`), which the checker
    measures against `requires approval`. Both key the requirement by token,
    so a scoped host emission carries its scope into the model rather than
    its name or `*` (issue #1455)."""
    caps: dict[str, set[str]] = {
        e.name: set(e.capabilities or ()) or {e.name}
        for e in prog.externs
        if getattr(e, "classification", "") in ("emission", "witnessed")}
    calls: dict[str, list[str]] = {}
    passed: dict[str, set[str]] = {}
    for fn in prog.fn_decls:
        calls[fn.name], passed[fn.name] = _fn_body_calls(fn.body)
    changed = True
    while changed:
        changed = False
        for name, called in calls.items():
            reached: set[str] = set()
            for callee in called:
                reached |= caps.get(callee, set())
            for ref in sorted(passed.get(name, ())):
                if caps.get(ref):
                    reached.add("*")
                    reached |= caps[ref]
            if reached and not reached <= caps.get(name, set()):
                caps.setdefault(name, set()).update(reached)
                changed = True
    return caps


# -------------------------------------------------- whole-Prog export (#276)
#
# G5 (teardown purity) and G8 (boundary surface) are stated over a `Prog` —
# the extern table plus the fn call graph — not over one statement (design
# docs/design/456-ambient-and-prog-export.md, slice C). The `I` row carries a
# statement's call heads and nothing about what those heads REACH, so it
# cannot feed `RevL.G5Classified.registrations` / `RevL.G8Classified.stmtSurface`.
# The `EX`/`FN`/`PG` rows below carry the reach graph itself; the oracle
# rebuilds `RevL.Lemmas.Prog` from them, and `reference_from_tsv` recomputes
# the same reach INDEPENDENTLY in Python (a small fixed point) so the diff is
# two implementations of the model's fold over one set of facts.


def _undo_callee(expr: object) -> str | None:
    """The bare name an extern `undo`/`compensate` slot's top-level call
    names, mirroring `lower._undo_callee_name` (item 440): a plain call to a
    bare name, or a bare var. Any other shape (an arrow, a field chain) is
    unresolvable and reported as `-`, which is the fail-closed reading the
    reach fold then gives it (`lookupExtern`/`lookupFn` both miss)."""
    if isinstance(expr, ExprCall) and isinstance(expr.callee, ExprVar):
        return expr.callee.name
    if isinstance(expr, ExprVar):
        return expr.name
    return None


_UNBOUND = object()


class _InverseCtx(NamedTuple):
    """What one bracket inverse's indirections resolve against."""
    bindings: dict           # `let` name -> the value it was bound to
    emitting: set            # `_fn_emitting`: emission externs + fns reaching one
    externs: dict            # extern name -> classification
    requires: dict           # require local -> service
    handles: dict            # spawn handle var -> child component
    psvc: dict               # component -> provide key -> service
    aliases: dict            # provision aliases, as the marker rule reads them
    services: dict           # service -> op -> declared `emission`


def _inverse_project(e, ctx: _InverseCtx, seen: frozenset = frozenset()):
    """The value `e` holds with every `let`-bound name replaced by what it was
    bound to, `_UNBOUND` when nothing is known (`lower._walk_inverse_emissions`'
    `_project`): through a name, a second name, a record field and a list
    element; an `if`/`match` value is handed back whole, so every arm is read."""
    if isinstance(e, ExprVar):
        if e.name in seen or e.name not in ctx.bindings:
            return _UNBOUND
        value = ctx.bindings[e.name]
        held = _inverse_project(value, ctx, seen | {e.name})
        return value if held is _UNBOUND else held
    if isinstance(e, ExprField):
        base = _inverse_project(e.target, ctx, seen)
        if isinstance(base, ExprRecord):
            for key, item in base.fields:
                if key == e.name:
                    held = _inverse_project(item, ctx, seen)
                    return item if held is _UNBOUND else held
            return None
        return _UNBOUND
    if isinstance(e, ExprIndex):
        base = _inverse_project(e.target, ctx, seen)
        if isinstance(base, ExprList):
            index = e.index
            if isinstance(index, ExprLit) and isinstance(index.value, int) \
                    and not isinstance(index.value, bool):
                if not 0 <= index.value < len(base.items):
                    return None
                item = base.items[index.value]
                held = _inverse_project(item, ctx, seen)
                return item if held is _UNBOUND else held
            return base
        return _UNBOUND
    return _UNBOUND


def _inverse_op(e: ExprField, ctx: _InverseCtx) -> "tuple[str, str] | None":
    """(service, op) when the field read `e` names an `emission` service
    operation: off a require binding (`net.send`), a spawn handle
    (`w.task.run`) or a local aliasing a provision (`t.run`)."""
    rv = _route_values(e)
    if rv is None or not rv[1]:
        return None
    res = _resolve_emission(rv[0], rv[1], ctx.requires, ctx.handles, ctx.psvc,
                            ctx.aliases)
    if res is None or not ctx.services.get(res[0], {}).get(res[1], False):
        return None
    return res


def inverse_reach_heads(expr: object, ctx: _InverseCtx) -> list[str]:
    """The heads a bracket inverse reaches through an INDIRECTION, issue
    #1792: `lower._walk_inverse_emissions`' arms that read a value rather
    than a call written in the slot.

      * a call to a `let`-bound arrow reaches what the arrow's body reaches;
      * an arrow literal's body is slot code, wherever it is dispatched;
      * a first-class reference to an emitting callable in value position
        (`app(wrap, key)`) reaches what it names;
      * a read of an `emission` service operation in value position
        (`dispatch1(w.task.run)`) is that crossing, one indirection later;
      * a `let`-bound name is read as its value, through a second name, a
        record field, a list element or an `if`/`match` arm.

    A call read out of a binding the body already evaluated is a value, not a
    crossing in the slot (`let t = emit mint(u)` then `undo store.remove(t)`),
    as the checker's `_computed` flag has it. A provision operation CALLED in
    the slot (`undo w.task.run(k)`) is not repeated here: it is an unmarked
    call to an `emission` operation, which the `G` row refuses.

    Returns names in first-reach order: a declared fn or extern, or the
    `<Service>.<op>` spelling of a service operation, which the exporter
    declares in the `Prog` as an `emission` boundary (`EX`)."""
    out: list[str] = []

    def add(name: str) -> None:
        if name not in out:
            out.append(name)

    def walk(e, seen_arrows: tuple, computed: bool) -> None:
        if e is None or isinstance(e, (str, int, float, bool)):
            return
        held = _inverse_project(e, ctx)
        if held is not _UNBOUND and held is not e:
            walk(held, seen_arrows, True)
            return
        if isinstance(e, ExprVar):
            if e.name in ctx.emitting:
                add(e.name)
            return
        if isinstance(e, ExprCall):
            callee = e.callee
            if not computed and isinstance(callee, ExprVar):
                name = callee.name
                cls = ctx.externs.get(name)
                if cls in ("emission", "witnessed") or (
                        cls is None and name in ctx.emitting):
                    add(name)
                elif isinstance(ctx.bindings.get(name), ExprArrow) \
                        and name not in seen_arrows:
                    walk(ctx.bindings[name].body, seen_arrows + (name,),
                         computed)
            for a in e.args:
                walk(a, seen_arrows, computed)
            return
        if isinstance(e, ExprField):
            op = _inverse_op(e, ctx)
            if op is not None:
                add(f"{op[0]}.{op[1]}")
            else:
                walk(e.target, seen_arrows, computed)
            return
        if isinstance(e, ExprArrow):
            walk(e.body, seen_arrows, False)
            return
        if dataclasses.is_dataclass(e) and not isinstance(e, type):
            for f in dataclasses.fields(e):
                walk(getattr(e, f.name), seen_arrows, computed)
            return
        if isinstance(e, (list, tuple)):
            for x in e:
                walk(x, seen_arrows, computed)

    walk(expr, (), False)
    return out


def _fn_body_calls(body: object) -> tuple[list[str], set[str]]:
    """`(bare-name callees in order, value-position names)` for one fn body,
    over the PARSER ast. A callee is bare when `_route` gives it an empty
    chain — a `send(x)` or `wrap(x)`, the shape `RevL.Lemmas.calleesOf`
    resolves; a `store.insert(...)` field crossing is not a fn/extern call and
    is skipped. A value-position name is a bare var that is NOT the callee of
    its call — the first-class reference `_emitting_capabilities` records in
    its `passed` set, from which the `star` marker (D9) is derived."""
    calls: list[str] = []
    values: set[str] = set()

    def walk(node: object, callee_pos: bool = False) -> None:
        if isinstance(node, ExprCall):
            rt = _route(node.callee)
            if rt and rt[1] == "" and rt[0] not in calls:
                calls.append(rt[0])
            walk(node.callee, callee_pos=True)
            for a in node.args:
                walk(a)
            return
        if isinstance(node, ExprVar):
            if not callee_pos and "." not in node.name:
                values.add(node.name)
            return
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for f in dataclasses.fields(node):
                walk(getattr(node, f.name))
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)

    for stmt in body:
        walk(stmt)
    return calls, values


def _prog_reach(externs: dict[str, tuple[str, list[str]]],
                fns: dict[str, list[str]]
                ) -> tuple[dict[str, frozenset[str]], dict[str, bool],
                           dict[str, set[str]]]:
    """The model's reach fold, recomputed in Python from the `EX`/`FN` facts.

    `externs` is `name -> (class, caps)`, `fns` is `name -> [callees]`. Returns
    `(reach_caps, reach_crosses, reach_names)`:

      * `reach_caps[n]` mirrors `RevL.Lemmas.reachCaps`: the union of
        `capsOfDecl` over every name reachable from `n` (an emission
        contributes its own name; a witnessed extern its declared scope, or
        its own name when unscoped; nothing else contributes);
      * `reach_crosses[n]` mirrors `(RevL.Lemmas.reachCls n).crosses`: some
        reachable name is `witnessed`/`emission` classified;
      * `reach_names[n]` is the transitive callee closure incl. `n`, stopping
        at externs exactly as `calleesOf` returns `[]` for one.

    Computed as a true fixed point (iterate to stability): the model uses a
    bounded `fuel = len(fns)`, which is exactly enough to reach this closure
    (a shortest path to a crossing visits each fn at most once), so the two
    agree and an under-fuelled oracle would show up as a mismatch."""
    def calleesof(n: str) -> list[str]:
        if n in externs:
            return []
        return fns.get(n, [])

    def declcaps(n: str) -> set[str]:
        if n in externs:
            cls, caps = externs[n]
            if cls == "emission":
                return {n}
            if cls == "witnessed":
                return set(caps) if caps else {n}
        return set()

    def declcrosses(n: str) -> bool:
        return n in externs and externs[n][0] in ("witnessed", "emission")

    names = set(externs) | set(fns)
    reach: dict[str, set[str]] = {n: {n} for n in names}
    changed = True
    while changed:
        changed = False
        for n in names:
            if n in externs:
                continue
            before = len(reach[n])
            for c in calleesof(n):
                reach[n] |= reach.get(c, {c})
            if len(reach[n]) != before:
                changed = True
    reach_caps: dict[str, frozenset[str]] = {}
    reach_crosses: dict[str, bool] = {}
    for n in names:
        caps: set[str] = set()
        crosses = False
        for m in reach[n]:
            caps |= declcaps(m)
            crosses = crosses or declcrosses(m)
        reach_caps[n] = frozenset(caps)
        reach_crosses[n] = crosses
    return reach_caps, reach_crosses, reach


def _star_tainted(fns_star: dict[str, bool], reach_names: dict[str, set[str]]
                  ) -> set[str]:
    """Names that reach a first-class-dispatch (`star`) fn (D9). A `star` fn
    hands an emitting callable to a dispatcher, so what it runs is not
    statically boundable and sits OUTSIDE the Lean model; every row touching
    such a name prints `n/a` on both sides. Transitive: a fn calling a star fn
    is tainted too."""
    star = {n for n, s in fns_star.items() if s}
    return {n for n, ns in reach_names.items() if ns & star}


def _resolve_emission(root: str, chain: str, requires: dict, handles: dict,
                      psvc: dict, aliases: dict | None = None
                      ) -> tuple[str, str] | None:
    """(svc, method) a call reaches, or None when not a boundary-typed
    receiver: a require binding (single-hop chain), a spawn handle
    (`w.task.run` => child's provide key `task` -> service, method `run`), or
    a local aliasing one of that handle's provisions.

    The ALIAS arm is the same crossing one binding later: `let t = w.task`
    then `t.run(p)` reads the same provision `w.task.run(p)` does, so the
    receiver is boundary-typed and the marker rule applies. Without it the
    model saw a plain local call and reported nothing, which is the shape the
    checker used to miss too (`g4_unmarked_alias_emission.rvl`)."""
    if root in requires:
        return requires[root], chain
    if root in handles and "." in chain:
        head, _, rest = chain.partition(".")
        if not rest:
            return None
        svc = psvc.get(handles[root], {}).get(head)
        return (svc, rest) if svc else None
    hit = _alias_hit(root, chain, aliases)
    if hit is not None:
        (comp, key), meth = hit
        if comp == SERVICE_PARAM:
            return key, meth  # a service-typed method parameter (#1682)
        svc = psvc.get(comp, {}).get(key)
        return (svc, meth) if svc else None
    return None


#: The alias marker for a provide method's own SERVICE-TYPED parameter (issue
#: #1682): `aliases[p] = (SERVICE_PARAM, <Service>)`. A call through it is a
#: crossing of that service's declared scopes, judged in the method, so it
#: resolves to the service directly rather than through a spawn handle.
SERVICE_PARAM = "@service-param"


def collect_service_params(c, psvc: dict, svc_objs: dict, aliases: dict) -> None:
    """Record every provide method's service-typed parameters as aliases of
    their service (issue #1682). Keyed by surface name over the whole
    component, as `collect_provision_aliases` is."""
    for stmt in c.body:
        if not isinstance(stmt, ProvideStmt):
            continue
        svc = svc_objs.get(psvc.get(c.name, {}).get(stmt.key))
        if svc is None:
            continue
        for pm in stmt.methods:
            decl = svc.methods.get(pm.name)
            if decl is None:
                continue
            for pname, (_dn, ptype) in zip(pm.params, decl.params):
                head, _ = parse_type(ptype or "")
                if head in svc_objs:
                    aliases[pname] = (SERVICE_PARAM, head)


def _alias_hit(root: str, chain: str, aliases: dict | None):
    """`((component, key), method)` when the receiver of `root.chain` is a
    provision alias, else None. The receiver is `root` itself (`t.run`), or a
    field or element read off it (`r.p.run`, `ps[0].run`), whose alias is
    keyed by the path (`r.p`, `ps[]`, issue #1509)."""
    if not aliases or not chain:
        return None
    parts = chain.split(".")
    name = root
    for part in parts[:-1]:
        name += part if part == "[]" else f".{part}"
    held = aliases.get(name)
    if isinstance(held, tuple):
        return held, parts[-1]
    return None


def collect_provision_aliases(node, handles: dict, aliases: dict) -> None:
    """Fill `aliases` (var -> (component, provide key)) from `let t = w.task`
    bindings, where `w` is a spawn handle. Runs after `collect_spawns`, whose
    `handles` it reads."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if type(node).__name__ == "LetStmt" and isinstance(getattr(node, "name", None), str):
        _note_value_aliases(node.name, getattr(node, "value", None), handles,
                            aliases)
    if isinstance(node, ExprCall) and isinstance(node.callee, ExprField) \
            and _alias_path(node.callee.target) is None:
        # a receiver written in place (issue #1681): what it holds, keyed by
        # the expression itself, which `_route_values` reads back
        held = _value_provision(node.callee.target, handles, aliases)
        if held is not None:
            aliases[_expr_key(node.callee.target)] = held
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            collect_provision_aliases(getattr(node, f.name), handles, aliases)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            collect_provision_aliases(x, handles, aliases)


def _alias_path(e) -> str | None:
    """`r`, `r.p`, `ps[]` for a value written as a name read through fields
    and elements, else None."""
    if isinstance(e, ExprVar):
        return e.name
    if isinstance(e, ExprField):
        base = _alias_path(e.target)
        return None if base is None else f"{base}.{e.name}"
    if isinstance(e, ExprIndex):
        base = _alias_path(e.target)
        return None if base is None else f"{base}[]"
    return None


def _value_provision(value, handles: dict, aliases: dict):
    """The (component, provide key) a value holds: the direct read off a
    spawn handle, a name (or a field or element read off one) that already
    aliases one, or an `if` whose two arms hold the same one. The checker
    reads the same thing as the value's static type (issue #1509)."""
    if isinstance(value, ExprField) and isinstance(value.target, ExprVar) \
            and value.target.name in handles:
        return (handles[value.target.name], value.name)
    if isinstance(value, ExprIf):
        then = _value_provision(value.then, handles, aliases)
        return then if then is not None and then == _value_provision(
            value.otherwise, handles, aliases) else None
    if isinstance(value, ExprBlockArm):
        # a statement-block match arm (issue #1729): its value is its tail,
        # read with the arm's own `let`s in scope, as `infer_ir` types the
        # `do` node the checker lowers it to
        inner = dict(aliases)
        for st in value.stmts:
            if isinstance(st, LetStmt):
                _note_value_aliases(st.name, st.value, handles, inner)
        return _value_provision(value.tail, handles, inner)
    if isinstance(value, ExprMatch):
        arms = [_value_provision(arm[-1], handles, aliases) for arm in value.arms]
        return arms[0] if arms and arms[0] is not None \
            and all(a == arms[0] for a in arms) else None
    if isinstance(value, ExprField) and isinstance(value.target, ExprRecord):
        for key, item in value.target.fields:
            if key == value.name:
                return _value_provision(item, handles, aliases)
        return None
    if isinstance(value, ExprIndex) and isinstance(value.target, ExprList):
        items = [_value_provision(i, handles, aliases) for i in value.target.items]
        return items[0] if items and items[0] is not None \
            and all(i == items[0] for i in items) else None
    path = _alias_path(value)
    held = aliases.get(path) if path is not None else None
    return held if isinstance(held, tuple) else None


def _note_value_aliases(name: str, value, handles: dict, aliases: dict) -> None:
    """Record what a `let name = value` binding holds: the provision itself
    (`let t = w.task`, a second hop, an `if` of one), or a record field or
    list element holding one, keyed `name.field` / `name[]` (issue #1509), and
    what a copy of such a record or list holds (`let r2 = r`)."""
    held = _value_provision(value, handles, aliases)
    if held is not None:
        aliases[name] = held
        return
    if isinstance(value, ExprRecord):
        for key, item in value.fields:
            held = _value_provision(item, handles, aliases)
            if held is not None:
                aliases[f"{name}.{key}"] = held
        return
    if isinstance(value, ExprList):
        items = [_value_provision(i, handles, aliases) for i in value.items]
        if items and items[0] is not None and all(i == items[0] for i in items):
            aliases[f"{name}[]"] = items[0]
        return
    path = _alias_path(value)
    if path is not None:
        for key in [k for k in aliases if k.startswith(f"{path}.")
                    or k.startswith(f"{path}[]")]:
            aliases[name + key[len(path):]] = aliases[key]


def _arg_provision(arg, handles: dict, aliases: dict) -> "tuple[str, str] | None":
    """The (component, provide key) a call ARGUMENT reads, or None: a direct
    spawn-handle provision (`w.task`) or a local aliasing one (`let t = w.task;
    f(t, ...)`). The same resolution `collect_provision_aliases` records for a
    `let` binding, applied to an argument expression."""
    if isinstance(arg, ExprField) and isinstance(arg.target, ExprVar) \
            and arg.target.name in handles:
        return (handles[arg.target.name], arg.name)
    if isinstance(arg, ExprVar) and arg.name in aliases:
        return aliases[arg.name]
    return None


def collect_arrow_param_aliases(body, handles: dict, aliases: dict,
                                services: dict) -> None:
    """Follow a spawn-handle provision across an ARROW PARAMETER binding at the
    application site, the sibling of `collect_provision_aliases` one indirection
    further (GHSA-wg4v-r47x-52p2 residual, examples/rejections/
    g4_arrow_param_emission.rvl).

    `let f = (t: Task, s: Str) => t.run(s)` then `f(w.task, prompt)` reaches the
    SAME crossing `w.task.run` is: the parameter's declared service type is the
    provenance, so the application binds `w.task` into `t` and the arrow body's
    `t.run` reads the provision. The checker follows exactly this
    (`lower._check_arrow_param_crossings`); the exporter records the parameter
    as a provision alias so `_resolve_emission` resolves the body crossing and
    the model's G4 marker rule judges it as the direct/`let`-aliased spellings
    are judged.

    Two passes over the component body: collect `let`-bound arrows (var ->
    arrow), then, at each application of one, alias every service-typed
    parameter that receives a provision argument. Runs after
    `collect_provision_aliases`, whose `aliases` it reads (an aliased argument)
    and extends (the parameter)."""
    arrows: dict[str, object] = {}

    def collect_arrows(node) -> None:
        if node is None or isinstance(node, (str, int, float, bool)):
            return
        if type(node).__name__ == "LetStmt" \
                and isinstance(getattr(node, "value", None), ExprArrow) \
                and isinstance(getattr(node, "name", None), str):
            arrows[node.name] = node.value
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for f in dataclasses.fields(node):
                collect_arrows(getattr(node, f.name))
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                collect_arrows(x)

    def apply_bindings(node) -> None:
        if node is None or isinstance(node, (str, int, float, bool)):
            return
        if isinstance(node, ExprCall) and isinstance(node.callee, ExprVar) \
                and node.callee.name in arrows:
            arrow = arrows[node.callee.name]
            params = list(getattr(arrow, "params", None) or [])
            ptypes = list(getattr(arrow, "param_types", None)
                          or getattr(arrow, "written_param_types", None) or [])
            ptypes += [None] * (len(params) - len(ptypes))
            for param, ptype, arg in zip(params, ptypes, node.args):
                head, _ = parse_type(ptype or "")
                if head not in services:
                    continue
                prov = _arg_provision(arg, handles, aliases)
                if prov is not None:
                    aliases[param] = prov
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for f in dataclasses.fields(node):
                apply_bindings(getattr(node, f.name))
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                apply_bindings(x)

    for stmt in body:
        collect_arrows(stmt)
    for stmt in body:
        apply_bindings(stmt)


def _reach_call(node: ExprCall, out: "set[tuple[str, str]]", region: str,
                requires: dict, handles: dict, psvc: dict, bounds: dict,
                em_set: set, emitting: set, aliases: dict | None,
                host_tokens: "dict[str, set[str]] | None",
                via_out: "dict[tuple[str, str], set[str]] | None" = None
                ) -> None:
    """The crossing ONE call head contributes (see `walk_reach`). The
    arguments are the caller's to walk, under whatever region encloses them:
    a call evaluated to produce an argument is not the marked crossing.

    `via_out`, when given, records HOW each pair was reached, the third
    spelling the provide-method bound reads (issue #3485): the `k.m` of a
    crossing through a required key (`emission_analysis.record_scope`), or
    `*` for a crossing that names no verb of the key: a resolved receiver, a
    host emission, a `fn` reaching one (`emission_analysis.unname`)."""
    rt = _route_values(node.callee)
    if not rt:
        return
    root, chain = rt

    def note(cap: str, bound: str, via: str) -> None:
        out.add((cap, bound))
        if via_out is not None:
            via_out.setdefault((cap, bound), set()).add(via)

    res = _resolve_emission(root, chain, requires, handles, psvc, aliases)
    if res is not None and region == "all":
        svc, meth = res
        hit = _alias_hit(root, chain, aliases)
        if (svc, meth) in em_set and (root in handles or hit is not None):
            # a crossing through a resolved receiver: a spawn handle, an alias
            # of one, a service-typed local, or a method's own service-typed
            # parameter (issues #1682, #1508). The BOUND column reads the op's
            # declared scope, `*` when bare, which is what the checker's
            # provider bound reads (`_resolved_crossings`); the attenuation
            # column stays `*`, as `_emit_step_caps_pairs` reads a non-`req`
            # head. No verb of a required key is crossed, so the VIA is `*`.
            mode, entries = bounds[(svc, meth)]
            if mode == "any":
                note("*", "*", "*")
            else:
                for e in entries:
                    note("*", e, "*")
        elif (svc, meth) in em_set:
            mode, entries = bounds[(svc, meth)]
            via = f"{root}.{meth}"
            if mode == "any":
                # No declared token: the SERVICE names the boundary
                # for the fold, in its own namespace; the BOUND
                # column still reads the wiring key (item 561).
                note(_undeclared_cap(svc), root, via)
            else:
                for e in entries:
                    note(_declared_cap(e), _canon_cap(root, e), via)
    elif res is None and region == "all" and root in emitting:
        # A host emission. The two namespaces part company here (#1169 F3):
        # the attenuation fold gives it the unnameable `*` whatever the
        # extern is called (`_emit_step_caps_pairs`: a non-`req` target is
        # `Cap("*")`), but the provide-method BOUND names the capability
        # TOKENS the call reaches, read off `_emitting_capabilities`' fixed
        # point (`_emitting_tokens`), which `_method_emissions` measures
        # against the declared `emission[...]` entries. An unscoped
        # `extern emission fn wire` is the token `wire`, which is why
        # `Db.execute` can be declared `emission[wire, ...]` at all; a SCOPED
        # `extern emission[pay] fn charge` is `pay` and not `charge` ("a
        # scope replaces the name", issue #1455); a named fn reaching either
        # carries the tokens it reaches, and `*` beside them only for a
        # first-class reference, as the checker's fold adds it.
        reached = (host_tokens or {}).get(root) or {"*"}
        for token in sorted(reached):
            note("*", token, "*")


def walk_reach(node, out: "set[tuple[str, str]]", region: str, requires: dict,
               handles: dict, psvc: dict, bounds: dict, em_set: set,
               emitting: set, aliases: dict | None = None,
               host_tokens: "dict[str, set[str]] | None" = None,
               via_out: "dict[tuple[str, str], set[str]] | None" = None
               ) -> None:
    """Collect the emission caps `node` crosses, each as the PAIR
    `(attenuation spelling, bound spelling)` — the two namespaces a crossing
    has (see `_canon_cap` / `_declared_cap`). The caller keeps whichever half
    its surface reads; nothing downstream has to re-derive the other.

    `region` is "emit-step" (count only MARKED crossings — the attenuation
    surface, like `_collect_emit_caps_pairs`) or "all" (also count any
    resolved emission call — a provide method's reach for the bound, like
    `_method_emissions.walk`). A spawn-handle emission is the unnameable
    `*` in both namespaces; a host emission (an emission extern, or a fn
    reaching one) is `*` for the fold and the capability tokens it reaches
    for the bound (`_reach_call`). `host_tokens` is the file's
    `_emitting_tokens` table. `via_out`, when given, collects per pair how
    it was reached (`_reach_call`): the F row's third column.

    An `emit` marks its HEAD call only: `_emit_step_caps_pairs` reads the
    step's `expr.target` and nothing beneath it, so the arguments (and a
    `compensate` slot or `with` clause) keep the ENCLOSING region. For the
    F row that region is already "all" and nothing moves; for the A surface
    it stops a call evaluated inside an emit's argument list from counting
    as a marked crossing (#1169 F2, the `walk_calls` leak's twin)."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    args = (requires, handles, psvc, bounds, em_set, emitting, aliases,
            host_tokens, via_out)
    if isinstance(node, (EmitStmt, EmitExpr)) and not isinstance(node, type):
        expr = getattr(node, "expr", None)
        if isinstance(expr, ExprCall):
            _reach_call(expr, out, "all", *args)
            for a in expr.args:
                walk_reach(a, out, region, *args)
        else:
            walk_reach(expr, out, "all", *args)
        if dataclasses.is_dataclass(node):
            for f in dataclasses.fields(node):
                if f.name != "expr":
                    walk_reach(getattr(node, f.name), out, region, *args)
        return
    if isinstance(node, ExprCall):
        _reach_call(node, out, region, *args)
        for a in node.args:
            walk_reach(a, out, region, *args)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            walk_reach(getattr(node, f.name), out, region, *args)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            walk_reach(x, out, region, *args)


# ---------------------------------------- the approval floor (issue #1455)
#
# Item 246's declaration-owned floor (`lower._require_declared_approval`): a
# marked crossing that reaches a capability TOKEN some extern declared
# `requires approval` for must carry a `with` edge whose `Approval[C]` scope
# covers it. The model states the rule (`RevL.G4Approval.CrossingOK`); the
# exporter carries the three facts it is stated over:
#
#   AR <file> <token>               an approval-required token
#                                   (`lower._approval_index`'s `required`)
#   AX <file> <comp> <ord> <token>  one token marked crossing `ord` reaches
#                                   (`lower._approval_crossed_caps`)
#   AE <file> <comp> <ord> <scope>  that crossing's `with` edge, absent when
#                                   it has none
#
# One crossing per `emit` head (step or value form), plus one per emission
# crossing in a step's `compensate` slot, which shares the step's edge
# (`lower._compensate_crossings`). Only files that declare an
# approval-required token carry the rows: elsewhere every crossing is
# admitted by construction and a row would agree about nothing.


class _ApprovalCtx(NamedTuple):
    """What one component's crossings resolve against."""
    requires: dict           # require local -> service
    bounds: dict             # (service, op) -> (mode, declared entries)
    em_set: set              # (service, op) pairs declared `emission`
    handles: dict            # spawn handle var -> child component
    psvc: dict               # component -> provide key -> service
    aliases: dict            # provision aliases, as the marker rule reads them
    extern_caps: dict        # emission extern -> its tokens
    host_tokens: dict        # `_emitting_tokens`


def _approval_required(prog) -> list[str]:
    """`lower._approval_index`'s `required`: every extern that declares
    `requires approval` contributes its capability TOKENS, its declared scope
    when it has one and its name otherwise. Keyed by token, so the
    requirement belongs to the capability, not to the extern."""
    return sorted({token for e in prog.externs
                   if getattr(e, "requires_approval", False)
                   for token in (list(e.capabilities or ()) or [e.name])})


def _op_tokens(bounds: dict, svc: str, meth: str) -> "list[str] | None":
    """A service operation's declared scope, `*` when it declares none; None
    when the service has no such operation."""
    bound = bounds.get((svc, meth))
    if bound is None:
        return None
    _mode, entries = bound
    return list(entries) if entries else ["*"]


def _approval_tokens(call: object, ctx: _ApprovalCtx) -> list[str]:
    """`lower._approval_crossed_caps` over the AST: the tokens one marked
    crossing reaches, in the checker's order of resolution.

      1. a required service operation: its `emission[...]` scope, `*` when
         bare or unresolvable (`_emit_crossed_caps`, the `req` arm);
      2. a direct emission extern: its scope, or its name;
      3. a provision's op, however the receiver holds it: off a spawn
         handle, through a `let` alias, a field or element read off one, a
         receiver written in place (an `if`, a `match`, a record or list
         literal), a provide method's service-typed parameter, or an arrow's
         service-typed parameter that an application binds a provision into:
         the op's scope, `*` when bare (`_instance_get_call`,
         `_service_receiver_decl`, `_check_arrow_param_crossings`);
      4. a module `fn` (or a witnessed extern): the tokens it reaches
         (`env.emitting_caps`).

    Arm 3 reads the same alias table the marker rule does, through
    `_route_values`, so a receiver the `G` row resolves is the receiver the
    `AP` row resolves (issue #1455). An arrow never applied to a provision
    gets no alias and so reaches no token, as the checker admits it."""
    if not isinstance(call, ExprCall):
        return []
    rt = _route(call.callee)
    if rt is not None:
        root, chain = rt
        if root in ctx.requires and chain and "." not in chain:
            tokens = _op_tokens(ctx.bounds, ctx.requires[root], chain)
            return tokens if tokens is not None else ["*"]
        if not chain and root in ctx.extern_caps:
            return list(ctx.extern_caps[root])
    res = _provision_op(call, ctx)
    if res is not None:
        return _op_tokens(ctx.bounds, *res) or []
    if rt is not None and not rt[1] and rt[0] in ctx.host_tokens:
        return sorted(ctx.host_tokens[rt[0]])
    return []


def _provision_op(call: ExprCall, ctx: _ApprovalCtx) -> "tuple[str, str] | None":
    """(service, op) a call reaches through a provision receiver, read the
    way the marker rule reads it (`_route_values` over the alias table)."""
    rv = _route_values(call.callee)
    if rv is None:
        return None
    return _resolve_emission(rv[0], rv[1], {}, ctx.handles, ctx.psvc,
                             ctx.aliases)


def _is_emission_call_ast(call: ExprCall, ctx: _ApprovalCtx) -> bool:
    """`lower._is_emission_call` over the AST, for the crossings a
    `compensate` slot holds: a host callable that reaches a crossing, or an
    `emission` operation through a required service or a spawn handle."""
    rt = _route(call.callee)
    if rt is not None:
        root, chain = rt
        if not chain:
            return root in ctx.host_tokens
        if root in ctx.requires and "." not in chain:
            bound = ctx.bounds.get((ctx.requires[root], chain))
            return bound is not None and bound[0] != "plain"
    res = _provision_op(call, ctx)
    return res is not None and res in ctx.em_set


def _compensate_calls(node: object, ctx: _ApprovalCtx, out: list) -> None:
    """`lower._compensate_crossings`: every emission crossing in a
    `compensate` slot, outermost first. The slot is lowered bare, so a
    crossing there carries no marker and is found by walking."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, ExprCall) and _is_emission_call_ast(node, ctx):
        out.append(node)
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _compensate_calls(getattr(node, f.name), ctx, out)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _compensate_calls(x, ctx, out)


def _approval_edges(node: object, edges: dict) -> None:
    """Fill `edges` (name -> the scope of the `Approval[C]` it holds) from the
    bindings that produce one: `let a = await approval[C] { ... }`, a `let`
    annotated `Approval[C]`, and a `let` aliasing a name already held."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, LetApprovalStmt):
        edges[node.bind] = node.request.capability
    elif type(node).__name__ == "LetStmt":
        scope = _approval_scope_of(getattr(node, "type", None))
        value = getattr(node, "value", None)
        if scope is not None:
            edges[node.name] = scope
        elif isinstance(value, ExprVar) and value.name in edges:
            edges[node.name] = edges[value.name]
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _approval_edges(getattr(node, f.name), edges)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _approval_edges(x, edges)


def _approval_edge(expr: object, edges: dict) -> "str | None":
    """The scope a `with` clause's value carries. An expression the exporter
    cannot name is read as NO edge, the fail-closed direction: were the
    checker to admit it, the file would land in the fatal `formal-strict`."""
    if isinstance(expr, ExprVar):
        return edges.get(expr.name)
    return None


def _approval_crossings(node: object, ctx: _ApprovalCtx, edges: dict,
                        out: list) -> None:
    """Append `(tokens, edge)` for every marked crossing under `node`, in
    source order: an `emit` step's head under its `with` edge, then each
    crossing in its `compensate` slot under the same edge, and every `emit`
    value form with no edge (it has no `with` clause)."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, EmitStmt):
        edge = _approval_edge(node.approval, edges)
        out.append((_approval_tokens(node.expr, ctx), edge))
        comp: list = []
        _compensate_calls(node.compensate, ctx, comp)
        for call in comp:
            out.append((_approval_tokens(call, ctx), edge))
        head = node.expr
        _approval_crossings(head.args if isinstance(head, ExprCall) else head,
                            ctx, edges, out)
        return
    if isinstance(node, EmitExpr):
        out.append((_approval_tokens(node.expr, ctx), None))
        head = node.expr
        _approval_crossings(head.args if isinstance(head, ExprCall) else head,
                            ctx, edges, out)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _approval_crossings(getattr(node, f.name), ctx, edges, out)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _approval_crossings(x, ctx, edges, out)


def approval_rows(rel: str, comp, ctx: _ApprovalCtx, svc_objs: dict,
                  psvc: dict) -> list[str]:
    """The `AX`/`AE` rows of one component: its activation body under the
    approvals it mints, then each provide method under those plus its own
    `Approval[C]`-typed parameters (read off the service declaration, by
    position). A crossing that reaches no token gets no row: it cannot meet
    the floor."""
    act_edges: dict[str, str] = {}
    for stmt in comp.body:
        if not isinstance(stmt, ProvideStmt):
            _approval_edges(stmt, act_edges)
    crossings: list[tuple[list[str], "str | None"]] = []
    for stmt in comp.body:
        if not isinstance(stmt, ProvideStmt):
            _approval_crossings(stmt, ctx, act_edges, crossings)
    for stmt in comp.body:
        if not isinstance(stmt, ProvideStmt):
            continue
        svc = svc_objs.get(psvc.get(comp.name, {}).get(stmt.key))
        for pm in stmt.methods:
            edges = dict(act_edges)
            decl = svc.methods.get(pm.name) if svc is not None else None
            declared = [t for _n, t in (decl.params if decl is not None else [])]
            written = list(getattr(pm, "param_types", None) or [])
            for i, name in enumerate(pm.params):
                ptype = (written[i] if i < len(written) and written[i]
                         else declared[i] if i < len(declared) else None)
                scope = _approval_scope_of(ptype)
                if scope is not None:
                    edges[name] = scope
                else:
                    edges.pop(name, None)  # a parameter shadows the binding
            _approval_edges(pm.body, edges)
            _approval_crossings(pm.body, ctx, edges, crossings)
    rows: list[str] = []
    ord_ = 0
    for tokens, edge in crossings:
        if not tokens:
            continue
        for token in sorted(set(tokens)):
            rows.append("\t".join(["AX", rel, comp.name, str(ord_), token]))
        if edge is not None:
            rows.append("\t".join(["AE", rel, comp.name, str(ord_), edge]))
        ord_ += 1
    return rows


# ---------------------------------------- G-MODEL-PLACE (issue #1811)

#: The placement refusals the `MPV` row decides: a role, or a council member,
#: placed off the device for a confidentiality origin. The other
#: `model-placement` refusals (a duplicate arm, an unknown action, a council
#: among candidates) are shape rules, not this one.
MODEL_PLACE_MESSAGE = "may not leave"
#
# Placement: a `route model` arm may not send a confidentiality origin to a
# model role declared `off_device`, directly or through a council member that
# receives it (`model_route.check`). Reach (item 519): a component that
# consults a model role is held to the role's `reaches [...]`, so the role's
# reach must be covered by what the component holds
# (`lower._check_model_attenuation`). The model states the placement rule
# (`RevL.ModelPlace`) and decides the reach with the spawn rule's proved
# `attenuatesB`; the exporter carries the placed arms (`MP`, `MO`), the roles
# a component consults (`ME`) and each role's reach (`MRC`).

from revl import model_council as _model_council  # noqa: E402
from revl import model_route as _model_route  # noqa: E402
from revl.lower import (  # noqa: E402
    _consults_a_model as _lower_consults_a_model,
    _model_reach_caps as _lower_model_reach_caps,
)


def _model_tables(prog, rel: str) -> tuple[dict, dict]:
    """The file's validated model roles and councils, or empty tables when
    the declarations are themselves refused (another rule's business)."""
    try:
        roles = _model_route.roles(prog, rel)
    except RevlError:
        return {}, {}
    try:
        councils = _model_council.check(prog, rel)
    except RevlError:
        councils = {}
    return roles, councils


def model_place_rows(rel: str, comp, roles: dict, councils: dict
                     ) -> tuple[list[str], list[str]]:
    """The `MP` rows of one component's route arms, and the roles the arms
    name (every candidate, a council's every member) for the reach edges."""
    from revl.parser import ModelRouteStmt  # noqa: PLC0415

    rows: list[str] = []
    named: list[str] = []
    for stmt in comp.body:
        if not isinstance(stmt, ModelRouteStmt):
            continue
        for arm in stmt.arms:
            for name in list(getattr(arm, "candidates", None) or (arm.role,)):
                council = councils.get(name)
                if council is not None:
                    placement = _model_route._council_placement(council, roles)
                    named.extend(placement["member_roles"])
                    for m in _model_route.receiving_members(placement, arm.origin):
                        rows.append("\t".join(["MP", rel, comp.name, stmt.action,
                                               arm.origin, m["role"],
                                               m["residence"]]))
                elif name in roles:
                    named.append(name)
                    rows.append("\t".join(["MP", rel, comp.name, stmt.action,
                                           arm.origin, name,
                                           roles[name].residence]))
    return rows, named


def model_reach_rows(rel: str, comp, roles: dict, named: list[str],
                     held: set[str], crossed_names: set[str],
                     host_tokens: dict, caps_seen: set) -> list[str]:
    """The `ME` and `MRC` rows of one component: the roles it consults,
    by a block naming them or a crossing placed on them by a `model.<role>`
    token, when it consults a model at all (`lower._consults_a_model` over
    its held set)."""
    held_caps = {parse_cap(c) for c in held}
    if not roles or not _lower_consults_a_model(held_caps):
        return []
    crossed = {c.token for c in held_caps}
    for name in crossed_names:
        crossed.update(host_tokens.get(name) or ())
    edges = set(named)
    for token in crossed:
        role = _model_route.role_of_crossing(token, roles)
        if role is not None:
            edges.add(role)
    rows: list[str] = []
    for role in sorted(edges):
        if role not in roles:
            continue
        rows.append("\t".join(["ME", rel, comp.name, role]))
    return rows


def model_role_reach_rows(rel: str, roles: dict, caps_seen: set) -> list[str]:
    """The `MRC` rows of a file: each role's reach, `*` when undeclared."""
    rows: list[str] = []
    for name in sorted(roles):
        for cap in sorted({c.to_str() for c in _lower_model_reach_caps(roles[name])}):
            caps_seen.add(cap)
            rows.append("\t".join(["MRC", rel, name, cap]))
    return rows


# ---------------------------------------- G-COUNCIL-SPLIT (issue #1811)

#: The tie-policy refusal the `CTV` row decides: `on_tie` written to admit
#: when the members disagree. The other `model-council` refusals (an unknown
#: tie outcome, the aggregation vocabulary, the member rules, the quorum
#: basis, "exactly one aggregation") are other rules of the same code.
MODEL_COUNCIL_MESSAGE = "admits when the members disagree"

#: The tie outcome the checker reads when a council's `aggregate` clause
#: omits `on_tie` (`model_council._check_one`, rule 10). The exporter
#: resolves the default here for the same reason the `MO`/`MP` rows resolve a
#: role's residence: the row judges the outcome the checker judges, not the
#: spelling of its absence.
DEFAULT_TIE = "split"

#: The tie outcomes the checker refuses, spelled out in the harness rather
#: than read off the checker, so the reference's verdict is an independent
#: recomputation: widening `model_council.ADMITTING_TIE_OUTCOMES` moves the
#: checker alone and the disagreement surfaces as `missed-G-COUNCIL-SPLIT`.
COUNCIL_ADMITTING_TIES = ("allow", "admit", "proceed", "accept", "first", "any")


def council_rows(rel: str, prog) -> list[str]:
    """The `CV` rows of a file: one per DECLARED council, carrying the tie
    outcome the checker reads for it.

    Read off `prog.model_councils` and not off `_model_tables`' validated
    table: that table is empty when the file's declarations are refused, so
    exporting it would emit no row for exactly the files the row exists to
    catch. A council that declares no `aggregate` clause at all emits no row
    — no tie outcome was written for it, so the tie rule has nothing to
    decide and the refusal belongs to the aggregation rule."""
    rows: list[str] = []
    for decl in getattr(prog, "model_councils", ()):
        if not decl.aggregates:
            continue
        clause = decl.aggregates[0]
        tie = clause.on_tie if clause.on_tie is not None else DEFAULT_TIE
        rows.append("\t".join(["CV", rel, decl.name, tie]))
    return rows


# ---------------------------------------- G9 / G-SECRET-FLOW (issue #1811)
#
# THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK.
#
# `formal/RevL/Theorems/G9_NoAuthorityFromUntrusted.lean` states G9 over a
# `Flow`: a `Label` carried through a `List Step` to a `Sink`, admitted or not
# by `RevL.Lemmas.Admits`. Deciding that rule on the corpus needs the walk the
# CHECKER found, and the checker hands that back only at runtime —
# `taint._on_sink` names the hop chain in its hint and the sink, kind and
# origins in `navigate.refused`; `taint._refuse_confidential` names the chain
# in prose and carries no `navigate` at all. So the exporter asks the checker
# (`checker_refusal`) and carries what it says as one `TAINT` row per refusal:
#
#   TAINT  <file>  <code>  <category>  <class>  <kind>  <origins>  <steps>  <hops>
#
# The oracle reads the class and the origins and prints the rule's verdict at
# them (`Oracle.g9Verdicts` -> `RevL.G9Flow.g9RowB`, which decides `Admits`
# directly, the same polarity as every other row), so a `fail` is the rule
# VIOLATED at a sink the checker itself reported — the refusal the checker
# raised, explained rather than contradicted — and an `ok` where the checker
# refused is the fatal `missed-G9`.
#
# WHAT THIS ROW IS NOT. It decides the rule on the walk the checker
# DISCOVERED. It is NOT a proof, and not a test, that the checker's walk
# COVERS every tainting path in the file: a path `taint.py`'s propagation
# never reaches is a path this row never sees, and no row assembled from the
# checker's own output can report that. The coverage half is a SEPARATE row —
# the `GB`/`GP`/`GW`/`GC` rows below, issue #2108, stated in
# `formal/RevL/Theorems/G9Coverage.lean` over L0 `Body` and bridged to this
# harness by `RevLOracle.gcRowB`. `g9_coverage` prints the distinction,
# `formal/STATUS.md` states it, and the PR that added the row repeats it.
#
# NAMING. The coverage obligation was long attributed to roadmap item 418 step
# 9. That attribution was wrong and is corrected in `docs/v2.0-roadmap.md`:
# item 418 step 9's "after an operational semantics exists" is this row's
# PRECONDITION — the expressibility that made the obligation statable at all —
# not the obligation. The tracker is issue #2108.

#: The two checker refusals the `TAINT` row decides, as `code -> category`.
#: The two OTHER taint refusals are different rules and are deliberately left
#: outside: `G-SECRET` / `taint-secret` (a `Secret[T]` reaching a position it
#: may not) and `G9` / `taint-declassify` (a declassification that does not
#: clear). Matching the CATEGORY, not just the code, is what keeps them out.
TAINT_CODES = {"G9": "taint-flow", "G-SECRET-FLOW": "taint-secret-flow"}

#: The sink kind the checker spells (`taint._sink_kind_for`,
#: `_refuse_confidential`, `_refuse_secret`), as the `RevL.Lemmas.Sink` class
#: the rule is stated at. Spelled HERE rather than imported from the model, so
#: that renaming a class on either side is a diff and not a silent agreement.
TAINT_SINK_CLASSES = {
    "a shell command": "authority",
    "a policy update": "authority",
    "a UI actuation": "authority",
    "a capability name": "authority",
    "an extern host call (a disclosure sink)": "disclosure",
    "an emission crossing": "disclosure",
}

#: The origin names the rule reads, spelled here for the same reason.
TAINT_ORIGIN_NAMES = ("web", "net", "fs", "model", "input", "secret",
                      "confidential")

#: The label a taint refusal carries when the checker reports no structured
#: `navigate` block. `_refuse_confidential` says it in prose only: the value is
#: a `Secret[T]`, and `SECRET_ORIGIN`/`CONFIDENTIAL_ORIGIN` keep those two
#: disjoint, so a `Secret[T]` value's label is `confidential` alone. NOT
#: scraped out of the hint — the hint's escape text (`endorse[confidential]`)
#: names a declassifier, not the label, and the checker owns its spelling.
TAINT_ORIGINS_BY_CODE = {"G-SECRET-FLOW": "confidential"}

#: The checker's own sentence, split into the facts the row carries.
G9_KIND_RE = re.compile(r"flows into (.+?)(?: at argument \d+ of `| of `| - )")
G9_PATH_RE = re.compile(r"path is (.+?)(?:\.$| \(docs/)")
G9_STEP_SEP = " -> "

#: `rel -> why` for every taint refusal the row could NOT read. A gate finding,
#: not a silent `fail`: a row that decided an unreadable refusal would be
#: agreeing vacuously, and a checker that began reporting a new sink kind
#: should be made to say so here rather than pass.
_G9_UNREADABLE: dict[str, str] = {}


def _g9_admits(cls: str, label: list[str]) -> bool:
    """`RevL.Lemmas.Admits`, respelled over the sink classes the checker's
    taint refusals reach, so the reference's verdict is an INDEPENDENT
    recomputation: widening the Lean rule moves the model alone and the
    disagreement surfaces as a mismatch. `authority` is `Clean` — literal
    emptiness, not "no untrusted origin", because `authority_refuses_dirty`
    refuses a label carrying ANY origin, `secret` included."""
    if cls == "authority":
        return not label
    if cls == "disclosure":
        return "secret" not in label and "confidential" not in label
    return False


def _g9_label(origins: list[str]) -> list[str] | None:
    """An origins list as a label. `None` for a name the rule does not carry,
    so a partially-understood label is never truncated into a smaller — and
    more admissible — one."""
    return None if any(o not in TAINT_ORIGIN_NAMES for o in origins) \
        else list(origins)


def g9_rows(rel: str) -> list[str]:
    """The `TAINT` rows of one modeled file (issue #1811, group 2).

    See the section note above for what the row decides and, at length, what
    it does not. A file the checker accepts, a refusal outside the two codes,
    or a refusal the row cannot read emits no row — the last of those records
    a finding in `_G9_UNREADABLE` instead of deciding the unreadable."""
    err = checker_refusal(rel)
    if err is None or err.code not in TAINT_CODES:
        return []
    if TAINT_CODES[err.code] != err.category:
        return []
    refused = (err.navigate or {}).get("refused") or {}
    kind = refused.get("kind")
    if kind is None:
        m = G9_KIND_RE.search(err.message or "")
        kind = m.group(1) if m else None
    origins = refused.get("origins")
    if origins is None:
        spelled = TAINT_ORIGINS_BY_CODE.get(err.code)
        origins = [spelled] if spelled else None
    path = G9_PATH_RE.search(err.hint or "")
    if kind is None or origins is None or path is None:
        missing = ("sink kind" if kind is None else
                   "origins" if origins is None else "path")
        _G9_UNREADABLE[rel] = f"the {err.code} refusal names no {missing}"
        return []
    cls = TAINT_SINK_CLASSES.get(kind)
    if cls is None:
        _G9_UNREADABLE[rel] = (f"the {err.code} refusal reaches sink kind "
                               f"{kind!r}, which the row does not carry")
        return []
    label = _g9_label(origins)
    if label is None:
        _G9_UNREADABLE[rel] = (f"the {err.code} refusal carries origins "
                               f"{','.join(origins)!r}, which the row does "
                               "not carry")
        return []
    steps = path.group(1)
    return ["\t".join(["TAINT", rel, err.code, err.category, cls, kind,
                       ",".join(origins), steps,
                       str(steps.count(G9_STEP_SEP))])]


# ------------------------------- G9 COVERAGE (issue #2108)
#
# COVERAGE OF THE WALK, NOT THE RULE AT THE SINK.
#
# The `TAINT` row above decides the RULE on the sink class and label of the
# walk the checker DISCOVERED. It cannot say anything about whether that walk
# is the WHOLE body: a statement `taint.py`'s walk never reaches is a
# statement the `TAINT` row never sees. That is the gap issue #2108 names,
# and the two bugs that motivated it were both in the WALK, not the rule —
# `_walk_component_methods` skipped a component's activation body entirely,
# and a `Secret[T]` parameter was stripped inside its own receiver body
# (`_declared_param_origins` omitted `confidential_params` for provide
# methods). The formal layer could not state the missing obligation at all,
# because L0 had no `provide`/activation distinction and no typed parameters;
# `RevL.Syntax.Body` now has both, `RevL.G9Coverage.coversBodyB` decides the
# obligation, and this section is the corpus half.
#
# THE TWO SIDES ARE INDEPENDENT OBSERVATIONS.
#
#   GB  <file>  <comp>  <stmts>
#       The component body's ACTIVATION, as the PARSE sees it: how many
#       statements the activation declares. `0` means the body has no
#       activation scope at all — which `RevL.Syntax.Body.scopes` reads as no
#       scope — and it is a different observation from a walk that opened a
#       scope and visited nothing.
#
#   GP  <file>  <comp>  <key>  <method>  <stmts>  <params>
#       One provide method: its provide key, its name, the number of
#       statements its body declares, and its ORIGIN-CARRYING parameters
#       spelled `name:qual` and comma-joined (empty string for none). The
#       parameters are the ones the TAINT MODEL gives an origin
#       (`taint._declared_param_origins`) and NOT the ones the declaration
#       annotates: `route get "/notes/{id}"` makes `id` untrusted with no
#       annotation in sight, and the row must observe what the checker seeds,
#       not what the source spells. `plain` and `Trusted[T]` are excluded —
#       `RevL.Syntax.Qual.seedsOrigin` is the same filter.
#
#   GW  <file>  <comp>  <label>  <stmts>  <params>  <endorse>
#       One scope the shipped checker ACTUALLY WALKED, recorded while
#       `compile_files` ran. `label` is the walk's scope, translated from its
#       `<comp>.<method>` spelling to the body's `<provide key>.<method>` BY
#       NAME; `stmts` is the length of the body the walk was handed; `params`
#       are the origins `_seed_param_env` wrote into that body's own
#       environment, respelled as qualifiers; and `endorse` is the raw
#       `endorse_label` the walk was driven with, carried so the pinned
#       spelling is a column rather than a comment.
#
#   GC  <file>  <comp>  <scope>  coverage=ok|fail
#       The oracle's OUTPUT, not an export row: `RevLOracle.gcVerdicts`
#       decides `RevL.G9Coverage.coversBodyB` over `GB`/`GP`/`GW` and projects
#       it one row per scope, out to the longer of the two lists, so a walk
#       that opened FEWER scopes than the body still produces a NAMED `fail`
#       for the missing one.
#
# THE PRIVATE SEAMS THIS PINS (all in `src/revl/taint.py`, all private, and
# named here so a rename is a loud failure and not a silent agreement):
#
#   * `_walk_component_methods` and `_FlowChecker.run(self, body, env)` — the
#     walk is observed by wrapping `_walk_component_methods` itself and
#     installing a recording `_FlowChecker` subclass for the duration of that
#     ONE call, so every recorded `run` is by construction the real refusal
#     walk over a real component body. `_infer_scope_env` and
#     `_infer_signatures` also construct `_FlowChecker`s (over `_callables`,
#     with no `endorse_label`), so filtering on the checker's constructor
#     arguments would not have been enough. Only calls with `enforce` set are
#     recorded, and only the OUTERMOST call per label: `run` recurses into
#     nested bodies (a `for`/`if` arm) with the SAME `endorse_label`, so
#     recording every call would read a loop body's length as the scope's.
#   * `_FlowChecker.endorse_label` — `f"{component} activation"` for the
#     activation scope and `f"{component}.{method}"` for a provide method.
#     The recorder asserts BOTH spellings against the component it is walking
#     and records a problem when neither holds, so a spelling change is a
#     fatal `missed-G9-coverage-observation` rather than a loose match. A
#     component whose name the IR does not carry (`component` falsy) is a
#     problem too, not a fallback.
#   * `_seed_param_env(model, key, params, env)` — the walk's ONLY seeding
#     step for a body. The row reads the ENVIRONMENT it left, in insertion
#     order, which is the declaration order `RevL.Syntax.Scope.origins`
#     preserves; the env holds only the parameters the MODEL declares an
#     origin for, so an unqualified parameter is legitimately absent from it.
#
# WHAT THIS ROW IS NOT. It is not a proof that the walk is complete. It is
# the corpus half of `RevL.G9Coverage.walk_covers`: on every document the
# model is active for, the walk the checker performed visits every statement
# of the body the parse side enumerates and seeds every origin-carrying
# parameter. The model's own theorem is what generalises it, and
# `gcRowB_iff` is the proof that the oracle's procedure and the theorem are
# the same statement.
#
# A FILE THE OBSERVATION CANNOT SPEAK FOR EMITS NO ROW, AND IS COUNTED.
# A parse refusal, a file with no component, a file whose taint model is
# INACTIVE (the walk is never reached), and a file the checker REFUSES all
# make no coverage claim — the last because the walk that would have been
# observed never completed. They are counted in `_GC_CENSUS` and reported, so
# a corpus that stopped being observed fails the ratchet rather than passing
# it vacuously.
#
# THE TWO FAILURES THIS SECTION KEEPS APART.
#
#   missed-G9-coverage
#       The checker's walk did not cover the body: the observation succeeded
#       and disagreed.
#   missed-G9-coverage-observation
#       The harness could not observe the walk at all — the parse says the
#       component has scopes and the recorder captured NONE for it. That is
#       this harness's OWN blind spot (a renamed or moved seam), and folding
#       it into `missed-G9-coverage` would report a coverage failure that is
#       really an instrument failure. It is a distinct fatal bucket, and it
#       is why `g9coverage_coverage` fails when nothing was observed.

#: One component's coverage obligation as the export carries it:
#: `rel -> [(component, body scopes, walk scopes)]`, each scope a
#: `(label, statement count, ["name:qual", ...])` triple. Read by
#: `g9coverage_coverage`.
_GC_ROWS: dict = {}

#: How the observation pass classified the corpus. Read by
#: `g9coverage_coverage` so a corpus that stopped being OBSERVED fails the
#: ratchet instead of passing it vacuously.
_GC_CENSUS: dict = {}

#: Files where the parse says a component has scopes and the recorder captured
#: NONE of them: the harness's own blind spot, bucketed as
#: `missed-G9-coverage-observation` and never as `missed-G9-coverage`.
_GC_UNOBSERVED: dict = {}

#: What a seeded origin spells as a qualifier. `retained:<policy>` collapses to
#: `retained`, because `RevL.Syntax.Scope.origins` compares the QUALIFIER and
#: the policy is a retention detail the coverage row does not carry. An origin
#: absent from this map is a fatal finding, never a silent agreement.
_GC_ORIGIN_QUAL = {"input": "untrusted", "confidential": "secret"}

#: The statement forms a component's activation scope does NOT contain.
#: `_walk_component_methods` builds `act_steps` with
#: `s.get("step") != "provide"`, giving each provide method its own scope
#: instead; `HandoffStmt`, `RouteStmt` and `ModelRouteStmt` lower to NO IR
#: step at all (`lower.py` `continue`s), so they are absent from `act_steps`
#: for a different reason. Kept as a tuple of PARSER classes rather than a
#: count, so a new statement form that the walk skips shows up as a count
#: mismatch rather than being silently absorbed.
_GC_NON_ACTIVATION = (ProvideStmt, HandoffStmt, RouteStmt, ModelRouteStmt)


def _gc_qual(origin: object) -> str | None:
    """The qualifier a seeded origin spells, or `None` for one this row does
    not carry — which the callers file as a finding, never as agreement."""
    if origin in _GC_ORIGIN_QUAL:
        return _GC_ORIGIN_QUAL[origin]
    if isinstance(origin, str) and origin.startswith(ORIGIN_PREFIX):
        return "retained"
    return None


def gc_provide_keys(prog) -> tuple[dict, list[str]]:
    """`{component: {method name: provide key}}` read off the PARSE.

    The walk labels a provide scope `"<component>.<method>"` and
    `RevL.Syntax.Body.scopes` labels it `"<provide key>.<method>"`. The
    translation between them is BY NAME through this map: a positional
    translation would make the label conjunct trivially true and the coverage
    row would then decide nothing. A method two provide blocks claim is a
    finding, not a coin toss."""
    out: dict = {}
    problems: list[str] = []
    for c in prog.components:
        if not isinstance(c, ComponentDecl):
            continue
        keys = out.setdefault(c.name, {})
        for stmt in c.body:
            if not isinstance(stmt, ProvideStmt):
                continue
            for m in stmt.methods:
                if m.name in keys and keys[m.name] != stmt.key:
                    problems.append(
                        f"{c.name}.{m.name}: claimed by provide "
                        f"{keys[m.name]!r} and {stmt.key!r}")
                    continue
                keys[m.name] = stmt.key
    return out, problems


def gc_body_scopes(rel: str, prog, model) -> tuple[dict, list[str]]:
    """The scopes of every component body in `prog`, as the PARSE plus the
    TAINT MODEL see them: `{component: [(label, stmts, [name:qual, ...])]}` in
    `RevL.Syntax.Body.scopes` order — the activation first and only when it
    has a statement, then one scope per provide method, in declaration order.

    Independent of the walk: the parse supplies the activation statements and
    the provide blocks, and the model supplies which declared parameters carry
    an origin. Nothing here reads the checker's output, so the two sides of
    the comparison can only agree by the checker actually walking the body."""
    out: dict = {}
    problems: list[str] = []
    for c in prog.components:
        if not isinstance(c, ComponentDecl):
            continue
        scopes: list = []
        act = [s for s in c.body if not isinstance(s, _GC_NON_ACTIVATION)]
        if act:
            scopes.append(("activation", len(act), []))
        for stmt in c.body:
            if not isinstance(stmt, ProvideStmt):
                continue
            for m in stmt.methods:
                seeded = taint._declared_param_origins(model, m.name)
                params: list[str] = []
                for i, name in enumerate(m.params or []):
                    if i not in seeded:
                        continue
                    origins = sorted(seeded[i])
                    if len(origins) != 1:
                        problems.append(
                            f"{rel}/{c.name}.{m.name}: parameter {name!r} "
                            f"carries origins {origins} — the row carries one "
                            "qualifier per parameter")
                        continue
                    qual = _gc_qual(origins[0])
                    if qual is None:
                        problems.append(
                            f"{rel}/{c.name}.{m.name}: parameter {name!r} "
                            f"origin {origins[0]!r} is not a qualifier this "
                            "row carries")
                        continue
                    params.append(f"{name}:{qual}")
                scopes.append((f"{stmt.key}.{m.name}", len(m.body or []), params))
        labels = [s[0] for s in scopes]
        if len(set(labels)) != len(labels):
            problems.append(
                f"{rel}/{c.name}: scopes {labels} are not distinct, so a "
                "per-scope verdict could not name one")
            continue
        out[c.name] = scopes
    return out, problems


class _GCRecorder:
    """The scopes the SHIPPED checker's walk actually opened.

    Installed only for the duration of one `compile_files` call, over one
    file, so `component` is that call's own component argument and the
    recorded `run`s are the real refusal walks. `model` is read off the same
    call: `lower.py` binds `check_taint` into its own namespace at import
    time, so patching `revl.taint.check_taint` would never fire."""

    def __init__(self, rel: str, keys: dict):
        self.rel = rel
        self.keys = keys
        self.scopes: dict = {}
        self.problems: list[str] = []
        self.component = ""
        self.depth = 0
        self.calls = 0
        self.active: list[bool] = []
        self.model = None

    def note(self, checker, body, env) -> None:
        """Record one scope visit. The `endorse_label` spellings are asserted
        here, against the component being walked."""
        comp = self.component
        label = checker.endorse_label
        if not comp:
            self.problems.append(
                f"{self.rel}: the walk opened {label!r} but "
                "`_walk_component_methods` passed no `component` argument, so "
                "no body could be named")
            return
        if label == f"{comp} activation":
            scope = "activation"
        elif label.startswith(comp + "."):
            method = label[len(comp) + 1:]
            key = self.keys.get(comp, {}).get(method)
            if key is None:
                self.problems.append(
                    f"{self.rel}/{comp}: the walk opened {label!r} but no "
                    f"provide block implements {method!r} — the walk's label "
                    "and the body's cannot be reconciled by name")
                return
            scope = f"{key}.{method}"
        else:
            self.problems.append(
                f"{self.rel}: endorse_label {label!r} is neither "
                f"{(comp + ' activation')!r} nor {comp + '.<method>'!r} — the "
                "pinned spelling has moved")
            return
        params: list[str] = []
        # Insertion order, not sorted: `_seed_param_env` seeds in declaration
        # order and `Scope.origins` preserves it, so the two lists are
        # compared in the order the checker made them.
        for name, value in env.items():
            origins = sorted(value.origins)
            if len(origins) != 1:
                self.problems.append(
                    f"{self.rel}/{comp}/{scope}: seeded parameter {name!r} "
                    f"carries origins {origins} — the row carries one "
                    "qualifier per parameter")
                continue
            qual = _gc_qual(origins[0])
            if qual is None:
                self.problems.append(
                    f"{self.rel}/{comp}/{scope}: seeded parameter {name!r} "
                    f"origin {origins[0]!r} is not a qualifier this row carries")
                continue
            params.append(f"{name}:{qual}")
        self.scopes.setdefault(comp, []).append((scope, len(body), params))


@contextlib.contextmanager
def _gc_observation(rel: str, keys: dict):
    """Observe one file's checker run. Both seams are restored on the way out,
    including when the compile refuses."""
    rec = _GCRecorder(rel, keys)
    orig_walk = taint._walk_component_methods
    orig_cls = taint._FlowChecker
    sig = inspect.signature(orig_walk)

    def walk(*a, **kw):
        bound = sig.bind(*a, **kw)
        bound.apply_defaults()
        rec.component = bound.arguments.get("component") or ""
        rec.depth = 0
        rec.calls += 1
        rec.model = bound.arguments["model"]
        rec.active.append(bool(rec.model.active))

        class _Recording(orig_cls):
            def run(self, body, env):
                outer = rec.depth == 0
                rec.depth += 1
                try:
                    if outer and getattr(self, "enforce", False):
                        rec.note(self, body, dict(env))
                    return super().run(body, env)
                finally:
                    rec.depth -= 1

        taint._FlowChecker = _Recording
        try:
            return orig_walk(*a, **kw)
        finally:
            taint._FlowChecker = orig_cls

    taint._walk_component_methods = walk
    try:
        yield rec
    finally:
        taint._walk_component_methods = orig_walk


def _gc_covers(body: list, walk: list) -> list[tuple[str, str]]:
    """`RevL.G9Coverage.coversB` at the carried columns, respelled in Python so
    the reference's verdict is an INDEPENDENT recomputation of the three
    conjuncts the theorem names — label, statement count, origin-carrying
    parameters — out to the longer of the two lists, so a walk that opened
    FEWER scopes still yields a named `fail` for the missing one."""
    out: list[tuple[str, str]] = []
    for i in range(max(len(body), len(walk))):
        s = body[i] if i < len(body) else None
        w = walk[i] if i < len(walk) else None
        label = (s[0] if s is not None else (w[0] if w is not None else ""))
        ok = (s is not None and w is not None and w[0] == s[0]
              and w[1] == s[1] and w[2] == s[2])
        out.append((label, "ok" if ok else "fail"))
    return out


def _gc_params(field: str) -> list[str]:
    """One carried `name:qual,name:qual` column as a list. The empty string is
    the empty list, and a member that is not `name:qual` stops the run rather
    than being dropped: the oracle's `parseParams` returns `none` for the same
    spelling, which would DROP the whole row on that side, so a silent drop
    here would disagree with a silent drop there."""
    if not field:
        return []
    out: list[str] = []
    for member in field.split(","):
        name, sep, qual = member.partition(":")
        if not sep or not name or not qual or ":" in qual:
            raise SystemExit(
                f"differential oracle: malformed G9 coverage parameter "
                f"{member!r}")
        out.append(member)
    return out


def g9coverage_rows(rel: str, prog) -> list[str]:
    """The `GB`/`GP`/`GW` rows of one modeled file (issue #2108), plus the
    `CT`/`CR` rows of the same compile (item 260, issue #2743).

    `GB`/`GP` come from the parse plus the taint model; `GW` from a real
    `compile_files` run with the walk observed. The IR that run produced is
    also handed to `cardinality_rows`, so the checker is compiled ONCE per
    modeled file and both rows read the same run. Also fills `_GC_ROWS` (the
    per-component comparison the ratchet re-runs under shortening) and
    `_GC_CENSUS`/`_GC_UNOBSERVED`.

    A file the checker REFUSES emits no row: the walk that would have been
    observed never completed, so the row has no subject. That is counted, not
    dropped, and it is NOT a coverage failure — see `g9coverage_coverage`."""
    try:
        with _gc_observation(rel, gc_provide_keys(prog)[0]) as rec:
            doc = compile_files([str(REPO / rel)])
    except RevlError:
        _GC_CENSUS["refused"] = _GC_CENSUS.get("refused", 0) + 1
        _CARD_CENSUS["refused"] = _CARD_CENSUS.get("refused", 0) + 1
        return []
    # The same compile carries the IR the CARD row (item 260, issue #2743)
    # reads its crossing counts off, so one checker run feeds both rows.
    card_rows = cardinality_rows(rel, doc)
    if rec.model is None:
        # The checker short-circuits before the taint pass: no walk, no claim.
        _GC_CENSUS["no_walk"] = _GC_CENSUS.get("no_walk", 0) + 1
        return card_rows
    if not any(rec.active):
        _GC_CENSUS["inactive"] = _GC_CENSUS.get("inactive", 0) + 1
        return card_rows
    _GC_CENSUS["active"] = _GC_CENSUS.get("active", 0) + 1
    _GC_CENSUS["walk_calls"] = _GC_CENSUS.get("walk_calls", 0) + rec.calls
    _GC_CENSUS["scopes"] = _GC_CENSUS.get("scopes", 0) + sum(
        len(v) for v in rec.scopes.values())

    _keys, key_problems = gc_provide_keys(prog)
    body, problems = gc_body_scopes(rel, prog, rec.model)
    problems = [f"{rel}: {p}" for p in key_problems] + problems
    problems.extend(f"{rel}: {p}" for p in rec.problems)

    rows: list[str] = []
    per_file: list = []
    for comp, scopes in body.items():
        walk = rec.scopes.get(comp, [])
        if scopes and not walk:
            _GC_UNOBSERVED[rel] = (
                f"the parse gives {comp} {len(scopes)} scope(s) and the "
                "recorder captured none")
        act = next((n for lb, n, _p in scopes if lb == "activation"), 0)
        rows.append("\t".join(["GB", rel, comp, str(act)]))
        for label, n, params in scopes:
            if label == "activation":
                continue
            key, _, method = label.partition(".")
            rows.append("\t".join(["GP", rel, comp, key, method, str(n),
                                   ",".join(params)]))
        for label, n, params in walk:
            rows.append("\t".join(["GW", rel, comp, label, str(n),
                                   ",".join(params), f"{comp} {label}"]))
        per_file.append((comp, scopes, walk))
    _GC_ROWS[rel] = per_file
    _GC_CENSUS["components"] = _GC_CENSUS.get("components", 0) + len(per_file)
    _GC_CENSUS.setdefault("findings", []).extend(problems)
    return rows + card_rows


def g9coverage_coverage() -> list[str]:
    """The non-vacuity ratchet for the `GB`/`GP`/`GW`/`GC` rows (issue #2108).

    COVERAGE OF THE WALK, which is the half the `TAINT` row cannot state. The
    ratchet has to fail in three different ways, and each of them has bitten:

      * the corpus must EXERCISE the row — at least one component with a
        non-empty activation scope and at least one provide scope — and the
        observation must have RUN (a nonzero active census with scopes
        recorded), so a corpus that stopped reaching the walk fails here
        instead of passing vacuously;
      * the observation must have SUCCEEDED for every component the parse says
        has scopes: a component the parse gives scopes and the recorder
        captured none for is `missed-G9-coverage-observation`, this harness's
        own blind spot, and NOT a coverage failure; and
      * the verdict must FLIP under each of four SHORTENINGS of the recorded
        walk — drop the activation scope, bump a count, strip a parameter, and
        add a scope the body does not have. `RevL.G9Coverage` proves each
        shortening is a distinct way to fail; this is the corpus half, and a
        row that returned a constant fails all four.

    A verdict that comes out `fail` on the corpus — the walk genuinely having
    skipped a scope the body has — is NOT reported here: it is
    `checker_alignment`'s `missed-G9-coverage` bucket, which names the file
    beside every other row's disagreement. The split is deliberate. This
    ratchet is evidence the row BITES; the bucket is the row's verdict.

    Returns findings, treated as gate failures."""
    findings = [f"g9 coverage observation: {rel}: {why}"
                for rel, why in sorted(_GC_UNOBSERVED.items())]
    findings.extend(f"g9 coverage: {p}" for p in _GC_CENSUS.get("findings", []))
    if not _GC_ROWS:
        findings.append("g9 coverage: no GB/GP/GW rows at all — the row would "
                        "decide nothing and agree vacuously")
        return findings
    if not _GC_CENSUS.get("active"):
        findings.append(
            "g9 coverage: the observation ran over no ACTIVE file — the "
            "recorder captured nothing, so the row is its own blind spot")
        return findings
    if not _GC_CENSUS.get("scopes"):
        findings.append(
            "g9 coverage: the observation recorded no SCOPE at all — the "
            "`_FlowChecker` seam this pins did not fire, so a `fail` row "
            "would be reporting a coverage failure that is really an "
            "instrument failure")
        return findings
    acts = provs = 0
    drop_act = bump = strip = extra = 0
    for rel, per_file in sorted(_GC_ROWS.items()):
        for comp, body, walk in per_file:
            if any(lb == "activation" for lb, _n, _p in body):
                acts += 1
            if any(lb != "activation" for lb, _n, _p in body):
                provs += 1
            if not walk:
                continue
            if _gc_covers(body, [w for w in walk if w[0] != "activation"]) \
                    != _gc_covers(body, walk):
                drop_act += 1
            bumped = [(lb, n + 1, p) for lb, n, p in walk]
            if _gc_covers(body, bumped) != _gc_covers(body, walk):
                bump += 1
            stripped = [(lb, n, p[:-1]) for lb, n, p in walk]
            if _gc_covers(body, stripped) != _gc_covers(body, walk):
                strip += 1
            more = walk + [("activation", 1, [])]
            if _gc_covers(body, more) != _gc_covers(body, walk):
                extra += 1
    if not acts:
        findings.append(
            "g9 coverage: no component in the corpus has a non-empty "
            "activation scope, so the row never decides the historical "
            "activation-skip bug")
    if not provs:
        findings.append(
            "g9 coverage: no component in the corpus has a provide scope, so "
            "the row never decides a receiver body")
    if not drop_act:
        findings.append(
            "g9 coverage: dropping the activation scope from every recorded "
            "walk changes no verdict — the row does not read the scope list")
    if not bump:
        findings.append(
            "g9 coverage: bumping a visited-statement count changes no "
            "verdict — the row does not read the count")
    if not strip:
        findings.append(
            "g9 coverage: stripping a seeded parameter changes no verdict — "
            "the row does not read the parameters")
    if not extra:
        findings.append(
            "g9 coverage: adding a scope the body does not have changes no "
            "verdict — the row does not read the label list")
    if not findings:
        print(f"g9 coverage: {len(_GC_ROWS)} files over "
              f"{_GC_CENSUS['components']} components "
              f"({acts} with an activation scope, {provs} with a provide "
              f"scope), observation "
              f"active={_GC_CENSUS['active']} "
              f"inactive={_GC_CENSUS.get('inactive', 0)} "
              f"refused={_GC_CENSUS.get('refused', 0)} "
              f"no-walk={_GC_CENSUS.get('no_walk', 0)}, each verdict flipping "
              "under dropping the activation scope, bumping a count, "
              "stripping a parameter and adding a scope — coverage of the "
              "checker's walk ON THE CORPUS")
    return findings

# ---------------------------------------- emission cardinality bound (item 260)
#
# THE `CARD` ROW, and what it is for. `src/revl/cardinality.py` reports, per
# component and capability, how many times one activation can cross that
# capability, or `unbounded` when it cannot prove a finite number. The paper
# (`docs/research/papers/P08-static-cost-ceilings-cardinality-slo.md`) carried
# that analysis with no Lean theorem behind it, and said so. Issue #2743 asks
# for the count to be proved and for a row that checks the proof's fold
# against the number the shipped checker reports.
#
# `RevL.Cardinality.bound` is the proof's fold over a small crossing syntax:
# a sequence sums, a branch takes the worse arm, a bounded loop multiplies its
# body by the iteration ceiling. The exporter below turns the checker's IR
# into that syntax, one command per (component, capability) for every
# capability the checker reports a FINITE bound for:
#
#   CT <file> <comp> <token> <node> <nil|cross|seq|branch|loop> <a> <b>
#       one node of the command. `seq`/`branch` name their two children,
#       `loop` carries the iteration ceiling in `a` and its body in `b`, and
#       `nil`/`cross` carry `-` in both.
#   CR <file> <comp> <token> <root> <bound>
#       the command's root node and the number the checker REPORTED for that
#       capability (`cardinality(ir)[comp]["per_capability"][token]["bound"]`).
#   CARD <file> <comp> <token> <card=ok|fail>
#       the oracle's OUTPUT: the Lean model's `bound` over the exported
#       command equals the reported number (`RevLOracle.cardRowB`), and the
#       reference folds the same rows independently (`_card_fold`).
#
# WHAT IS INDEPENDENT, AND WHAT IS NOT. The checker's report is the shipped
# `cardinality()`. The exported command is built from the IR by
# `_card_steps`/`_card_expr`, and the number the row compares is the fold of
# that command, computed twice (Lean `bound`, Python `_card_fold`). Derived
# here and not taken from the checker: the sum and the max, the retry
# multiplier (`_card_retry`, read from the service method's `retry` in the
# IR) and the recognition of an arrow binding (`_card_arrow_names`). NOT
# independent: the traversal follows `cardinality.count_steps` and
# `count_expr` arm for arm (which nodes are `if`, `match`, a `req` call, a
# spawn-handle call), and which method declares which capability token is
# read from the same IR table. A bug in what counts as a crossing, or in
# where a branch sits, is shared by both sides and is not found by this row.
#
# THE ROW GOES RED. A `CARD` row whose fold differs from the reported bound is
# a fatal finding (`cardinality_coverage`), naming the file, component and
# capability. Both sides print `fail` for it and so agree with each other, so
# the differential alone would count it as agreement; the finding is what
# turns it into a red gate.
#
# WHAT IS OUT OF THE ROW, AND COUNTED. The exporter builds a tree only for
# the shapes it can mirror faithfully: a crossing in an `if` arm, a
# `match`, a `req`-target emission call, a spawn-handle provision call and
# the retry multiplier. A crossing reached through an `fn` call, a
# first-class arrow, a value-position callable or a loop is left to the
# checker's classification, which reports it `unbounded`; the exporter
# does the same (`_card_steps` returns None) and `_CARD_CENSUS["unmodelled"]`
# counts it, so the row cannot silently claim a count for a shape it could
# not build. Rows the checker itself reports `unbounded` for are counted in
# `_CARD_CENSUS["unbounded"]` and carry no `CR`: there is no finite number to
# compare, and the theorem says nothing about an unbounded body.
#
# THE LOOP CASE IS NOT ON THE CORPUS. Every loop that reaches the token is
# declined above, so no exported command contains a `loop` node: the loop
# multiply is proved in Lean (`RevL.Cardinality.runs_le_bound`, witnessed by
# `witness_loop_runs`) and is not exercised by this row.
#
# THE RATCHET. `cardinality_coverage` fails the gate unless the corpus
# exercises both combinators (a sequence and a branch), the row has rows at
# all, and ADDING ONE CROSSING to a row's command flips that row's verdict
# from ok to fail. The mutation is on the Python side only: it runs the
# serializer, the reference rebuild and `_card_fold`, so a fold or rebuild
# that ignored the exported count fails it. `RevLOracle.cardRowB_iff` is what
# rules out a constant Lean decider, which this mutation cannot reach.

#: One exported command per (file, component, token): the tree and the
#: checker's reported bound. Read by `cardinality_coverage`.
_CARD_ROWS: dict = {}

#: How the cardinality pass classified the corpus, so a corpus that stopped
#: reaching the row fails the ratchet instead of passing vacuously.
_CARD_CENSUS: dict = {}

#: Bounded reports whose command this mirror could not build (an `fn`/arrow
#: reach or a loop). Counted and reported, never silently agreed with.
_CARD_UNMODELLED: dict = {}


def _card_seq(items: list) -> tuple:
    """Fold crossing shapes in evaluation order. `("n",)` (nothing) is
    dropped so a sequence carries only the parts that cross."""
    items = [i for i in items if i != ("n",)]
    if not items:
        return ("n",)
    out = items[-1]
    for item in reversed(items[:-1]):
        out = ("s", item, out)
    return out


def _card_branch(a: tuple, b: tuple) -> tuple:
    """The worse arm. Two identical arms collapse to one: the bound does not
    depend on which branch was taken, only on the worse count."""
    if a == b:
        return a
    return ("b", a, b)


def _card_crosses(tree: tuple) -> bool:
    """Whether a shape contains a crossing at all. Used to decide whether a
    loop body is in this row's fragment: a loop that reaches a crossing is
    what the checker calls `unbounded`, so no finite tree may claim it."""
    kind = tree[0]
    if kind == "x":
        return True
    if kind in ("s", "b"):
        return _card_crosses(tree[1]) or _card_crosses(tree[2])
    if kind == "l":
        return _card_crosses(tree[2])
    return False


def _card_fold(tree: tuple) -> int:
    """The REFERENCE fold: the same arithmetic `RevL.Cardinality.bound`
    proves, written once in Python for the corpus half. It is deliberately a
    separate implementation from `src/revl/cardinality.py`'s fold; that is
    what makes the three-way agreement a check."""
    kind = tree[0]
    if kind == "n":
        return 0
    if kind == "x":
        return 1
    if kind == "s":
        return _card_fold(tree[1]) + _card_fold(tree[2])
    if kind == "b":
        return max(_card_fold(tree[1]), _card_fold(tree[2]))
    return tree[1] * _card_fold(tree[2])


def _card_retry(spec: dict) -> int:
    """How many times one crossing of a service method may fire per
    activation: the first attempt plus the declared `retry` ceiling. Read off
    the IR's method spec here and not off the checker's `_retry_mult`, so a
    change to the checker's multiplier disagrees with this row."""
    return (spec.get("retry") or 0) + 1


def _card_arrow_binding(step) -> bool:
    """A `let` or an assignment whose value is an arrow literal: an arrow
    bound to a name, counted at its invocations and not where it is written."""
    if not isinstance(step, dict) or step.get("step") not in ("let", "assign"):
        return False
    value = step.get("value")
    return isinstance(value, dict) and value.get("kind") == "arrow"


def _card_arrow_names(node, out: set) -> None:
    """The names a component body binds an arrow to, by `let` or assignment,
    at any depth."""
    if isinstance(node, dict):
        if _card_arrow_binding(node):
            out.add(node.get("name"))
        for child in node.values():
            _card_arrow_names(child, out)
    elif isinstance(node, list):
        for child in node:
            _card_arrow_names(child, out)


def _card_steps(steps, token: str, requires: dict, services: dict,
                arrows: set):
    """One body (a list of IR steps) as a crossing shape for `token`, or
    `None` when the shape is outside this row's fragment.

    Mirrors `cardinality.count_steps`: an `if` sums its condition and takes
    the worse arm; a loop only contributes when it does not reach the token;
    a `provide` block is the sequence of its method bodies; an arrow binding
    is counted at its invocations, not where it is written. Unlike the
    checker, a loop that reaches the crossing, an `fn`, an arrow or a
    value-position callable make the WHOLE command unmodelled (`None`)
    instead of contributing an uncountable crossing."""
    out: list = []
    for step in steps or []:
        kind = step.get("step")
        if kind == "if":
            cond = _card_expr(step.get("cond"), token, requires, services, arrows)
            then = _card_steps(step.get("then") or [], token, requires,
                               services, arrows)
            els = _card_steps(step.get("else") or step.get("otherwise") or [],
                              token, requires, services, arrows)
            if cond is None or then is None or els is None:
                return None
            out.append(("s", cond, _card_branch(then, els)))
        elif kind in ("while", "for"):
            body = _card_steps(step.get("body") or [], token, requires,
                               services, arrows)
            if body is None:
                return None
            if _card_crosses(body):
                # The checker's count_steps sums a component-body loop
                # defensively, but its own reach pass calls a crossing behind
                # a loop `unbounded`; a finite row may not carry it.
                return None
            out.append(("n",))
        elif kind == "provide":
            for method in step.get("methods") or []:
                sub = _card_steps(method.get("body") or [], token, requires,
                                  services, arrows)
                if sub is None:
                    return None
                out.append(sub)
        elif _card_arrow_binding(step):
            continue
        else:
            sub = _card_expr(step, token, requires, services, arrows)
            if sub is None:
                return None
            out.append(sub)
    return _card_seq(out)


def _card_expr(node, token: str, requires: dict, services: dict,
               arrows: set):
    """One expression (or step, through `_card_steps`' default arm) as a
    crossing shape for `token`, or `None` outside the fragment.

    The two crossing arms are `cardinality.count_expr`'s: a `req`-target
    emission call and a spawn-handle provision call, each multiplied by the
    declared retry ceiling. Branch nodes take the worse arm; every other
    child is evaluated and therefore sums."""
    if isinstance(node, dict):
        kind = node.get("kind")
        if kind in ("fn", "arrow"):
            # A callee body this mirror does not follow. The checker reaches
            # it through the fn/arrow pass and reports the token `unbounded`
            # when it crosses, so a bounded row cannot need it.
            return None
        if kind == "name" and node.get("id") in arrows:
            # A bound arrow in value position: the checker's `_arrow_escape`
            # reports the token `unbounded`, so there is no finite row here,
            # and a row must not count it as nothing.
            return None
        total: list = []
        if kind == "call":
            callee = node.get("callee")
            if isinstance(callee, dict) and (callee.get("id") in arrows
                                             or callee.get("name") in arrows):
                # A call to a bound arrow: the checker follows the body
                # (issue #1757) and can report a FINITE count, so declining
                # is the only honest answer this mirror can give.
                return None
            target = node.get("target")
            if isinstance(target, dict) and target.get("kind") == "req":
                svc = requires.get(target.get("name"))
                spec = (((services.get(svc) or {}).get("methods") or {})
                        .get(node.get("method")) or {})
                if spec.get("emission"):
                    declared = spec.get("capabilities")
                    tokens = sorted(declared) if declared is not None else ["*"]
                    if token in tokens:
                        total.extend([("x",)] * _card_retry(spec))
            callee = node.get("callee")
            if isinstance(callee, dict) and callee.get("kind") == "field":
                recv = callee.get("target")
                if isinstance(recv, dict) \
                        and recv.get("kind") == "instance-get":
                    svc = recv.get("service")
                    spec = (((services.get(svc) or {}).get("methods") or {})
                            .get(callee.get("name")) or {})
                    if spec.get("emission"):
                        declared = spec.get("capabilities")
                        tokens = (sorted(declared)
                                  if declared is not None else ["*"])
                        if token in tokens:
                            total.extend([("x",)] * _card_retry(spec))
        if kind == "match":
            scrutinee = _card_expr(node.get("scrutinee"), token, requires,
                                   services, arrows)
            arms = [_card_expr(arm.get("body"), token, requires, services, arrows)
                    for arm in node.get("arms") or []]
            if scrutinee is None or any(arm is None for arm in arms):
                return None
            worst = ("n",)
            for arm in arms:
                worst = _card_branch(worst, arm)
            return _card_seq([scrutinee, worst])
        if kind == "if":
            cond = _card_expr(node.get("cond"), token, requires, services, arrows)
            then = _card_expr(node.get("then"), token, requires, services, arrows)
            els = _card_expr(node.get("otherwise"), token, requires, services, arrows)
            if cond is None or then is None or els is None:
                return None
            return _card_seq([cond, _card_branch(then, els)])
        for value in node.values():
            sub = _card_expr(value, token, requires, services, arrows)
            if sub is None:
                return None
            total.append(sub)
        return _card_seq(total)
    if isinstance(node, list):
        subs = [_card_expr(item, token, requires, services, arrows) for item in node]
        if any(sub is None for sub in subs):
            return None
        return _card_seq(subs)
    return ("n",)


def _card_emit_rows(out: list, rel: str, comp: str, token: str,
                    counter: list, tree: tuple) -> int:
    """Serialize one command, node ids allocated parent first. Returns the
    node's id; the top call's return is the command's root."""
    node_id = counter[0]
    counter[0] += 1
    kind = tree[0]
    if kind in ("n", "x"):
        out.append("\t".join(["CT", rel, comp, token, str(node_id),
                              "nil" if kind == "n" else "cross", "-", "-"]))
        return node_id
    if kind in ("s", "b"):
        left = _card_emit_rows(out, rel, comp, token, counter, tree[1])
        right = _card_emit_rows(out, rel, comp, token, counter, tree[2])
        out.append("\t".join(["CT", rel, comp, token, str(node_id),
                              "seq" if kind == "s" else "branch",
                              str(left), str(right)]))
        return node_id
    body = _card_emit_rows(out, rel, comp, token, counter, tree[2])
    out.append("\t".join(["CT", rel, comp, token, str(node_id), "loop",
                          str(tree[1]), str(body)]))
    return node_id


def cardinality_rows(rel: str, doc: dict) -> list[str]:
    """The `CT`/`CR` rows of one modeled file whose IR is `doc`.

    One (component, capability) pair per capability the checker reports a
    finite bound for. A report the mirror cannot build a command for is
    counted in `_CARD_CENSUS`, not turned into a guessed row."""
    try:
        report = cardinality(doc)
    except Exception as exc:  # noqa: BLE001 - a harness failure is a finding
        _CARD_CENSUS.setdefault("failures", []).append(f"{rel}: {exc!r}")
        return []
    comps = {c.get("name"): c for c in doc.get("components") or []}
    services = doc.get("services") or {}
    rows: list[str] = []
    for comp_name, entry in sorted(report.items()):
        comp = comps.get(comp_name)
        if comp is None:
            _CARD_CENSUS.setdefault("findings", []).append(
                f"{rel}: the report names component {comp_name!r} the IR "
                "does not carry")
            continue
        requires = comp.get("requires") or {}
        arrows: set = set()
        _card_arrow_names(comp.get("body") or [], arrows)
        for token, info in sorted(entry["per_capability"].items()):
            if info.get("kind") != "bounded":
                _CARD_CENSUS["unbounded"] = \
                    _CARD_CENSUS.get("unbounded", 0) + 1
                continue
            tree = _card_steps(comp.get("body") or [], token, requires,
                               services, arrows)
            if tree is None:
                _CARD_CENSUS["unmodelled"] = \
                    _CARD_CENSUS.get("unmodelled", 0) + 1
                _CARD_UNMODELLED.setdefault(rel, []).append(
                    f"{comp_name}.{token}")
                continue
            counter = [0]
            node_rows: list[str] = []
            root = _card_emit_rows(node_rows, rel, comp_name, token, counter,
                                   tree)
            rows.extend(node_rows)
            rows.append("\t".join(["CR", rel, comp_name, token, str(root),
                                   str(info["bound"])]))
            _CARD_ROWS[(rel, comp_name, token)] = (tree, info["bound"])
            _CARD_CENSUS["rows"] = _CARD_CENSUS.get("rows", 0) + 1
    return rows


def _card_from_rows(nodes: dict, node_id: int, fuel: int | None = None):
    """Rebuild a command from its `CT` nodes, or None for a malformed tree.
    `fuel` bounds the recursion so a hostile/duplicated row cannot loop."""
    if fuel is None:
        fuel = len(nodes) + 1
    if fuel == 0:
        return None
    row = nodes.get(node_id)
    if row is None:
        return None
    kind = row[0]
    if kind in ("nil", "cross"):
        return ("n",) if kind == "nil" else ("x",)
    if kind in ("seq", "branch"):
        try:
            left_id, right_id = int(row[1]), int(row[2])
        except (IndexError, ValueError):
            return None
        left = _card_from_rows(nodes, left_id, fuel - 1)
        right = _card_from_rows(nodes, right_id, fuel - 1)
        if left is None or right is None:
            return None
        return (kind[0] if kind == "seq" else "b", left, right)
    if kind == "loop":
        try:
            count, body_id = int(row[1]), int(row[2])
        except (IndexError, ValueError):
            return None
        body = _card_from_rows(nodes, body_id, fuel - 1)
        if body is None:
            return None
        return ("l", count, body)
    return None


def _card_shape_counts(tree: tuple, out: dict) -> None:
    """Tally the combinators a corpus row exercises, for the ratchet."""
    kind = tree[0]
    if kind in ("s", "b"):
        out[kind] = out.get(kind, 0) + 1
        _card_shape_counts(tree[1], out)
        _card_shape_counts(tree[2], out)
    elif kind == "l":
        out["l"] = out.get("l", 0) + 1
        _card_shape_counts(tree[2], out)


def cardinality_coverage(reference: dict | None = None,
                         formal: dict | None = None) -> list[str]:
    """The findings of the `CT`/`CR`/`CARD` rows (item 260, issue #2743).

    A DISAGREEMENT IS A FINDING. A row whose fold differs from the number the
    checker reported is one fatal finding, naming the file, component and
    capability. The reference and the Lean oracle compute the same
    `fold == reported`, so both print `fail` and the differential counts that
    as agreement; this is what makes the row able to go red when the shipped
    analysis and the model disagree. `reference` and `formal` are the two
    sides' `CARD` verdict maps (`Verdicts.cards`), so a row either side calls
    `fail` is a finding even when the Python fold here says `ok`.

    The row also has to fail when there is nothing to decide, when the corpus
    never exercises a combinator, and when the fold stops reading the count.
    The last is a MUTATION: adding one crossing to EVERY row's exported
    command must make the reference rebuild and fold differ from the reported
    bound. The mutation is on the Python side only (serializer, rebuild,
    `_card_fold`); `RevLOracle.cardRowB_iff` is what rules out a constant
    Lean decider.

    The `unmodelled` and `unbounded` counts are printed, never silently
    dropped: a corpus that moved every row out of the fragment would otherwise
    still pass.
    """
    findings = [f"cardinality: {p}"
                for p in _CARD_CENSUS.get("findings", [])]
    findings.extend(f"cardinality: {p}"
                    for p in _CARD_CENSUS.get("failures", []))
    if not _CARD_ROWS:
        findings.append(
            "cardinality: no CARD row at all - the row would decide nothing")
        return findings
    bad: dict = {}
    for key, (tree, bound) in sorted(_CARD_ROWS.items()):
        counted = _card_fold(tree)
        if counted != bound:
            bad[key] = (f"the model counts {counted} and the checker "
                        f"reports {bound}")
    for side, verdicts in (("reference", reference), ("formal", formal)):
        for key, verdict in sorted((verdicts or {}).items()):
            if verdict != "ok" and key not in bad:
                bad[key] = f"the {side} row is `{verdict}`"
    for (rel, comp, token), why in sorted(bad.items()):
        findings.append(
            f"cardinality: {rel}: {comp}: capability {token!r}: {why}, so "
            "the model and the shipped analysis disagree")
    shapes: dict = {}
    for _key, (tree, _bound) in sorted(_CARD_ROWS.items()):
        _card_shape_counts(tree, shapes)
    if not shapes.get("s"):
        findings.append(
            "cardinality: no exported command has a sequence, so the row "
            "never decides that crossings add")
    if not shapes.get("b"):
        findings.append(
            "cardinality: no exported command has a branch, so the row never "
            "decides that a bound takes the worse arm")
    unflipped = []
    for (rel, comp, token), (tree, bound) in sorted(_CARD_ROWS.items()):
        if (rel, comp, token) in bad:
            continue    # already a finding; the mutation says nothing new
        # Mutate the EXPORTED command by adding one crossing and run it back
        # through the same serializer and reference rebuild the real row uses,
        # so a broken serializer or rebuild fails this too.
        mutated = ("s", tree, ("x",))
        counter = [0]
        node_rows: list[str] = []
        root = _card_emit_rows(node_rows, rel, comp, token, counter, mutated)
        nodes = {int(r.split("\t")[4]): r.split("\t")[5:] for r in node_rows}
        rebuilt = _card_from_rows(nodes, root)
        if rebuilt is None or _card_fold(rebuilt) == bound:
            unflipped.append(f"{rel}: {comp}: {token!r}")
    if unflipped:
        findings.append(
            "cardinality: adding one crossing to an exported command "
            f"changes no verdict for {len(unflipped)} row(s), the first "
            f"being {unflipped[0]} - the row does not read the count")
    if not findings:
        print(f"cardinality: {len(_CARD_ROWS)} bounded capability rows, "
              f"{shapes.get('s', 0)} sequences and {shapes.get('b', 0)} "
              f"branches exercised, no row disagreeing with the checker, "
              f"each verdict flipping under one added crossing; "
              f"unbounded={_CARD_CENSUS.get('unbounded', 0)} "
              f"unmodelled={_CARD_CENSUS.get('unmodelled', 0)} "
              f"refused-files={_CARD_CENSUS.get('refused', 0)}")
    return findings


# ---------------------------------------- G-RETAIN (issue #1811 group 3)
#
# THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK.
#
# `formal/RevL/Theorems/GRetain.lean` states G-RETAIN: a `Retained[T, P]` value
# may not reach a persistence sink after `P`'s deadline. Unlike every other row
# in this file the verdict is not a function of the file's TEXT alone. It
# depends on WHEN the program is admitted, because `retention.RetentionPolicy.
# expired` compares the policy's `until` against one evaluation instant for the
# whole compile. So the row takes that instant as an EXPLICIT INPUT: this
# module PINS it (`retention.AS_OF_ENV`, set from `RETENTION_AS_OF` below
# before any checker call) and then carries the two instants the checker itself
# compared, as whole seconds since the Unix epoch:
#
#   RETAIN  <file>  <code>  <category>  <scope>  <sink>  <policy>  <until>  <now>  <chain>  <hops>
#
# `until` is the policy's own deadline and `now` is the instant the checker
# evaluated at, both read out of the checker's message and hint — never
# invented here. The oracle decides `RevL.GRetain.rowB` at those columns
# (`Oracle.retainVerdicts`), the same polarity as every other row, so a `fail`
# is the rule VIOLATED at a scope, a sink, a walk and a deadline the checker
# itself reported — the refusal the checker raised, explained rather than
# contradicted — and an `ok` where the checker refused is the fatal
# `missed-G-RETAIN`.
#
# WHAT THIS ROW IS NOT. It decides the rule on the persistence sink the checker
# DISCOVERED, on the walk the checker FOLLOWED to it, at the instant the
# checker COMPARED. It is NOT a proof, and not a test, that the checker's walk
# COVERS every retained path in the file: a path `taint.py`'s propagation never
# reaches is a path this row never sees, and no row assembled from the
# checker's own output can report that. Proving the search itself — growing the
# L0 bodies so the checker's coverage of the walk is proved — was tracked by
# issue #2108, which did exactly that for the G9 walk (`RevL.G9Coverage`, the
# `GB`/`GP`/`GW`/`GC` rows) and NOT for this one: G-RETAIN's own walk coverage
# is still unclaimed, and #2108 does not reach it. It was never roadmap item
# 418 step 9 — that step's "after an operational semantics exists" is the
# precondition, not the obligation. `retain_coverage` prints the distinction,
# `formal/STATUS.md` states it, and the PR that added the row repeats it.
#
# REPRODUCIBILITY. Because the instant is pinned, the verdict is a function of
# the file plus the pin and not of the wall clock: `retain_coverage` re-decides
# each row at instants it chooses (`now`, the deadline itself, a year before
# it) and requires the verdict to MOVE — that is what makes the row
# non-vacuous — and requires the instant the checker reported to be the one
# this module pinned, so a pin that stopped taking effect is a gate finding
# rather than a silent change of verdict.

#: The evaluation instant the harness pins for every checker call in this
#: process. Fixed, not the wall clock, so the `RETAIN` verdicts below are
#: reproducible byte-for-byte. The deadline the corpus document declares
#: (`2020-01-01T00:00:00Z`) is in the past at this instant, which is the state
#: that document exists to exercise.
RETENTION_AS_OF = "2026-01-01T00:00:00Z"

#: Set at import, BEFORE the first `compile_files`, so every checker call this
#: module makes — the exporter, `checker_refusal`, `checker_message`,
#: `checker_code` — evaluates retention at the same instant.
os.environ["REVL_RETENTION_AS_OF"] = RETENTION_AS_OF

#: The one refusal the `RETAIN` row decides, as `code -> category`. The
#: declaration-level sibling (`taint._refuse_retention_declaration`) carries the
#: same code and the same category and is a DIFFERENT judgment — it needs no
#: flow at all — so it is kept out by `GRETAIN_FLOW_RE`, which matches the
#: flow-level sentence only. That shape is modelled nowhere, so it falls
#: through to `out-of-fragment` exactly as the two taint refusals G9 excludes
#: fall through.
GRETAIN_CODES = {"G-RETAIN": "retention"}

#: The persistence scopes `RevL.GRetain.sinkOfScope` carries, spelled HERE
#: rather than imported from the model, so renaming one on either side is a
#: diff and not a silent agreement. The same ten as
#: `retention.PERSISTENCE_SINK_SCOPES`.
GRETAIN_SCOPES = ("db", "fs", "store", "kv", "blob", "archive", "index",
                  "cache", "queue", "wal")

#: The checker's own sentences, split into the facts the row carries.
#: `GRETAIN_FLOW_RE` is also the gate that keeps the declaration-level refusal
#: out: that one says "declares a persistence sink (`db`) whose argument 1
#: (`row`) is ..." and does not match.
GRETAIN_FLOW_RE = re.compile(
    r"flows into the persistence sink `(.+?)` \(a `(.+?)` crossing\)")
GRETAIN_POLICY_RE = re.compile(r"`Retained\[[^,]+, ([^\]`]+)\]`")
GRETAIN_NOW_RE = re.compile(
    r"deadline passed at (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)")
GRETAIN_UNTIL_RE = re.compile(
    r"may be kept until (\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)")
GRETAIN_PATH_RE = re.compile(r"The retaining path is (.+)")
GRETAIN_STEP_SEP = " -> "

#: `rel -> why` for every retention refusal the row could NOT read. A gate
#: finding, not a silent `fail`: a row that decided an unreadable refusal
#: would be agreeing vacuously, and a checker that began reporting a new
#: persistence scope should be made to say so here rather than pass.
_GRETAIN_UNREADABLE: dict[str, str] = {}


def _gretain_epoch(text: str) -> int | None:
    """An RFC-3339 UTC instant as whole seconds since the Unix epoch, or `None`.

    Whole seconds because the checker normalizes every deadline to UTC before
    comparing (`retention.parse_instant`) and prints the normalized form, so
    the comparison the rule makes is a comparison of two integers; the model
    (`RevL.GRetain.Instant`) carries the same two integers, which is what lets
    the kernel decide the row. Strict `Z` because that is the only spelling the
    checker's own messages emit."""
    try:
        dt = datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None
    return int(dt.replace(tzinfo=timezone.utc).timestamp())


def _gretain_reaches(chain: str, sink: str) -> bool:
    """`RevL.GRetain.reaches`, respelled in Python so the reference's verdict is
    an INDEPENDENT recomputation: changing the model alone surfaces as a
    mismatch. A single-hop chain IS the sink; a longer one must END at it."""
    return chain == sink or chain.endswith(GRETAIN_STEP_SEP + sink)


def _gretain_holds(scope: str, sink: str, chain: str, until: int,
                   now: int) -> bool:
    """`RevL.GRetain.rowB` at the exported columns, respelled. The rule HOLDS
    when the scope is one the model carries, the walk reaches the reported
    sink, and the deadline has NOT passed — `now <= until` is exactly the
    negation of the checker's strict `as_of > until`."""
    if scope not in GRETAIN_SCOPES:
        return False
    return _gretain_reaches(chain, sink) and now <= until


def retain_rows(rel: str) -> list[str]:
    """The `RETAIN` rows of one modeled file (issue #1811, group 3).

    See the section note above for what the row decides and, at length, what it
    does not. A file the checker accepts, a refusal outside the code, the
    declaration-level sibling refusal, or a refusal the row cannot read emits
    no row — the last of those records a finding in `_GRETAIN_UNREADABLE`
    instead of deciding the unreadable."""
    err = checker_refusal(rel)
    if err is None or err.code not in GRETAIN_CODES:
        return []
    if GRETAIN_CODES[err.code] != err.category:
        return []
    flow = GRETAIN_FLOW_RE.search(err.message or "")
    if flow is None:
        return []                    # the declaration-level sibling
    sink, scope = flow.group(1), flow.group(2)
    policy = GRETAIN_POLICY_RE.search(err.message or "")
    now_s = GRETAIN_NOW_RE.search(err.message or "")
    until_s = GRETAIN_UNTIL_RE.search(err.hint or "")
    path = GRETAIN_PATH_RE.search(err.message or "")
    if policy is None or now_s is None or until_s is None or path is None:
        missing = ("policy" if policy is None else
                   "the evaluation instant" if now_s is None else
                   "the deadline" if until_s is None else "the walk")
        _GRETAIN_UNREADABLE[rel] = f"the {err.code} refusal names no {missing}"
        return []
    now = _gretain_epoch(now_s.group(1))
    until = _gretain_epoch(until_s.group(1))
    if now is None or until is None:
        _GRETAIN_UNREADABLE[rel] = (
            f"the {err.code} refusal carries an instant the row cannot read as "
            "UTC seconds")
        return []
    if scope not in GRETAIN_SCOPES:
        _GRETAIN_UNREADABLE[rel] = (
            f"the {err.code} refusal reaches persistence scope {scope!r}, "
            "which the row does not carry")
        return []
    chain = path.group(1).strip()
    if not _gretain_reaches(chain, sink):
        _GRETAIN_UNREADABLE[rel] = (
            f"the {err.code} refusal reports the walk {chain!r}, which does "
            f"not reach the sink {sink!r} it names")
        return []
    return ["\t".join(["RETAIN", rel, err.code, err.category, scope, sink,
                       policy.group(1), str(until), str(now), chain,
                       str(chain.count(GRETAIN_STEP_SEP))])]


# ------------------------------- G4 inverse (issue #2097)
#
# THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK.
#
# Three checker rules carry the code `G4` and the category `inverse`, and the
# model states none of them until this row:
#
#   * `lower._check_host_release` (issue #1859) — the `undo` of a host
#     acquisition must be its FAMILY's release, on the handle it bound:
#     `Map.new` -> `drop`, `Pool.open` -> `close`, `Stream.source` -> `close`.
#   * `lower._check_extern_release` — the `undo` of an `extern acquire` must be
#     the call its own declaration named, applied to the handle it bound.
#   * `lower._method_effect_inverse` (issue #1945) — the `undo` of a host write
#     must be its table entry on the SAME receiver and the SAME key:
#     `Map.insert` -> `remove`, `Map.insert_if_absent` -> `remove`,
#     `Map.remove` -> `insert`.
#
# The row carries the arm, the acquisition, the inverse verb the checker
# DEMANDED, the spelling its own advice told the author to write, and the
# `undo` the checker actually READ at the site:
#
#   INV  <file>  <code>  <category>  <arm>  <acq>  <verb>  <inv>  <site>
#
# `verb` and `inv` are read out of the checker's refusal — never invented
# here — and `site` is read out of the file's AST, at the bracket whose
# acquisition the refusal named. The oracle decides `RevL.G4Inverse.rowB` at
# those columns (`Oracle.g4invVerdicts`), the same polarity as every other row,
# so a `fail` is the rule VIOLATED at an acquisition and a site the checker
# itself reported — the refusal explained rather than contradicted — and an
# `ok` where the checker refused is the fatal `missed-G4`.
#
# WHAT THIS ROW IS NOT. It decides the rule at the site the checker
# DISCOVERED. It is NOT a proof, and not a test, that the checker's walk
# COVERS every bracket, every `extern acquire` and every host write in the
# file: a bracket `lower` never reaches is a bracket this row never sees, and
# no row assembled from the checker's own refusal can see it. That coverage
# obligation is NOT roadmap item 418 step 9 — that step's "after an operational
# semantics exists" is the precondition for stating such an obligation, not the
# obligation. Issue #2108 discharged it for the G9 walk alone
# (`RevL.G9Coverage`); the inverse walk's is still unclaimed, here and in
# `formal/RevL/Theorems/G4Inverse.lean`.

#: The three arms, as `RevL.G4Inverse.kindOfString` spells them. Spelled HERE
#: rather than imported from the model, so renaming one on either side is a
#: diff and not a silent agreement.
G4INV_ARMS = ("host", "extern", "write")

#: `lower._HOST_ACQUIRE_VERBS` (`typecheck.py`) as `lower._host_release_of`
#: reads it, and `lower._HOST_WRITE_INVERSE` as `lower._host_write` reads it.
#: Restated here and in `RevL.G4Inverse` rather than imported from
#: `src/revl/`, so widening the checker's tables moves the checker alone and
#: the refusal becomes the harness's fatal `missed-G4` instead of a silent
#: agreement.
G4INV_HOST_RELEASE = {"Map.new": "drop", "Pool.open": "close",
                      "Stream.source": "close"}
G4INV_WRITE_INVERSE = {"Map.insert": "remove", "Map.insert_if_absent": "remove",
                       "Map.remove": "insert"}

#: The checker's own three sentences, split into the facts the row carries.
#: Anchored, so a refusal this row does not understand yields no row and is
#: recorded in `_G4INV_UNREADABLE` instead of being decided.
G4INV_HOST_RE = re.compile(
    r"^the `undo` of `let \S+ = effect (\S+)\(\.\.\.\)` must release THAT "
    r"handle: write `undo (\S+)\.(\w+)\(\)`$")
G4INV_EXTERN_RE = re.compile(
    r"^the `undo` of `(?:let \S+ = )?effect (\S+)\(\.\.\.\)` must be the "
    r"inverse `([^`]+)` declares(?:, on THAT handle)?: write `undo (.+)`$")
G4INV_WRITE_RE = re.compile(
    r"^the `undo` of `effect (\S+)\.(\w+)\(\.\.\.\)` must be its inverse on "
    r"the same handle and key: write `undo (.+)`$")

#: `rel -> why` for every `G4`/`inverse` refusal the row could NOT read. A
#: gate finding, not a silent `fail`: a row that decided an unreadable refusal
#: would be agreeing vacuously, and a checker that began demanding an inverse
#: outside its own tables should be made to say so here rather than pass.
_G4INV_UNREADABLE: dict[str, str] = {}


def _g4inv_spell_arg(a: object) -> str | None:
    """One argument of an `undo` call, spelled as the checker's own
    `_key_spelling`/`_source_spelling` spell it: a name as itself, a literal
    as JSON. `None` for a shape this row does not read."""
    if isinstance(a, ExprVar):
        return a.name
    if isinstance(a, ExprLit):
        return json.dumps(a.value)
    return None


def _g4inv_spell(e: object) -> str | None:
    """An `undo` expression as the checker's advice spells it, or `None` for a
    shape the row does not read. `store.remove("k")`, `store.drop()`,
    `log_flush()`."""
    if not isinstance(e, ExprCall):
        return None
    callee = e.callee
    if isinstance(callee, ExprField) and isinstance(callee.target, ExprVar):
        head = f"{callee.target.name}.{callee.name}"
    elif isinstance(callee, ExprVar):
        head = callee.name
    else:
        return None
    spelled = [_g4inv_spell_arg(a) for a in (e.args or ())]
    if any(a is None for a in spelled):
        return None
    return f"{head}({', '.join(spelled)})"


def _g4inv_blocks(stmts, out: list) -> None:
    """Every `LetEffect`/`EffectStmt` in a statement list, in SOURCE ORDER —
    the order the checker walks them, which is what makes the first violating
    bracket the one it refused. Descends the block forms the checker's own
    walk descends."""
    for ms in stmts or ():
        kind = type(ms).__name__
        if isinstance(ms, (LetEffect, EffectStmt)):
            out.append(ms)
        elif kind == "IfStmt":
            _g4inv_blocks(ms.then, out)
            _g4inv_blocks(ms.otherwise, out)
        elif kind in ("WhileStmt", "ForStmt", "StreamIterStmt"):
            _g4inv_blocks(ms.body, out)
        elif kind == "ProvideStmt":
            for pm in ms.methods:
                _g4inv_blocks(pm.body, out)


def _g4inv_candidates(prog) -> list[tuple[str, str, str, str]]:
    """`(arm, acq, site, recv)` for every bracket in the file that this row
    models, in source order. `recv` is the source-spelled receiver the checker
    names in its own sentence, or `""` for the arms that name none.

    `acq` is the FAMILY-QUALIFIED name the row's tables are keyed by
    (`Map.new`, `Map.insert`) or the extern's own name (`log_open`) — the same
    keys `lower._host_release_of`, `lower._host_write` and
    `lower._extern_acquire_of` build. A receiver whose family the file does
    not bind (`env.host_locals` has no entry) yields no candidate, so a refusal
    on it is the fatal `missed-G4` rather than a guessed row."""
    extern_acquire = {e.name for e in prog.externs
                      if e.classification == "acquire"}
    handles: dict[str, str] = {}
    for comp in prog.components:
        blocks: list = []
        _g4inv_blocks(comp.body, blocks)
        for stmt in blocks:
            route = _route(getattr(stmt.acquire, "callee", None))
            if route is None:
                continue
            root, chain = route
            if chain and root not in handles \
                    and f"{root}.{chain}" in G4INV_HOST_RELEASE \
                    and isinstance(getattr(stmt, "bind", None), str):
                handles[stmt.bind] = root
    out: list[tuple[str, str, str, str]] = []
    scopes = ([("component", c.body) for c in prog.components]
              + [("fn", f.body) for f in prog.fn_decls]
              + [("test", t.body) for t in prog.tests])
    for _scope, body in scopes:
        blocks = []
        _g4inv_blocks(body, blocks)
        for stmt in blocks:
            route = _route(getattr(stmt.acquire, "callee", None))
            site = _g4inv_spell(getattr(stmt, "undo", None))
            if route is None or site is None:
                continue
            root, chain = route
            if not chain:
                if root in extern_acquire:
                    out.append(("extern", root, site, ""))
                continue
            if root in handles:
                key = f"{handles[root]}.{chain}"
                if key in G4INV_WRITE_INVERSE:
                    out.append(("write", key, site, root))
                continue
            key = f"{root}.{chain}"
            if key in G4INV_HOST_RELEASE:
                out.append(("host", key, site, root))
    return out


def _g4inv_site(cands: list[tuple[str, str, str, str]], arm: str, acq: str,
                inv: str) -> str | None:
    """The `undo` the checker read at the bracket its refusal named: the first
    bracket on that arm and that acquisition whose `undo` is NOT the spelling
    the checker demanded — which is the first one it can have refused."""
    same = [c for c in cands if c[0] == arm and c[1] == acq]
    violating = [c for c in same if c[2] != inv]
    pick = violating or same
    return pick[0][2] if pick else None


#: The verb a demanded spelling names — the LAST segment of its callee, so
#: `store.remove(k)` -> `remove` and `log_close(log)` -> `log_close`. Read off
#: the checker's own advice rather than off this row's tables, so a checker
#: that began demanding a verb the row does not hold says so here instead of
#: agreeing with itself, and so all three arms' `verb` column means the same
#: thing. The extern arm NEEDS this: its sentence names the acquisition that
#: DECLARES the inverse (`` the inverse `log_open` declares ``), which is not
#: the inverse's own verb — that appears only in the advice.
G4INV_DEMAND_RE = re.compile(r"^(?:\w+\.)*(\w+)\(")


def _g4inv_demand_verb(inv: str) -> str | None:
    """The verb of a demanded spelling, or `None` for a shape whose verb this
    row cannot read. Used by all three arms, so `verb` is the advice's verb in
    every row and never the arm's own guess."""
    m = G4INV_DEMAND_RE.match(inv)
    return m.group(1) if m is not None else None


def g4inverse_rows(rel: str, prog) -> list[str]:
    """The `INV` rows of one modeled file (issue #2097).

    See the section note above for what the row decides and, at length, what it
    does not. A file the checker accepts, a refusal outside `G4`/`inverse`, or
    a refusal the row cannot read emits no row — the last of those records a
    finding in `_G4INV_UNREADABLE` instead of deciding the unreadable."""
    err = checker_refusal(rel)
    if err is None or err.code != "G4" or err.category != "inverse":
        return []
    message = err.message or ""
    cands = _g4inv_candidates(prog)
    m = G4INV_HOST_RE.match(message)
    if m is not None:
        arm, acq = "host", m.group(1)
        inv = f"{m.group(2)}.{m.group(3)}()"
    else:
        m = G4INV_EXTERN_RE.match(message)
        if m is not None:
            arm, acq, inv = "extern", m.group(1), m.group(3)
        else:
            m = G4INV_WRITE_RE.match(message)
            if m is None:
                _G4INV_UNREADABLE[rel] = (
                    "the G4/inverse refusal is not one of the three sentences "
                    "the row carries")
                return []
            arm, recv, acq_verb, inv = "write", m.group(1), m.group(2), m.group(3)
            same = [c for c in cands if c[0] == "write" and c[3] == recv
                    and c[1].endswith("." + acq_verb)]
            if not same:
                _G4INV_UNREADABLE[rel] = (
                    f"the G4/inverse refusal names the receiver {recv!r} and "
                    f"the write {acq_verb!r}, whose host family the file does "
                    "not bind — the row has no table to read")
                return []
            acq = same[0][1]
    verb = _g4inv_demand_verb(inv)
    if verb is None:
        _G4INV_UNREADABLE[rel] = (
            f"the G4/inverse refusal demands {inv!r}, whose verb the row "
            "cannot read")
        return []
    site = _g4inv_site(cands, arm, acq, inv)
    if site is None:
        _G4INV_UNREADABLE[rel] = (
            f"the G4/inverse refusal names the acquisition {acq!r}, which the "
            "file's brackets do not bind")
        return []
    return ["\t".join(["INV", rel, err.code, err.category, arm, acq, verb, inv,
                       site])]


# ------------------- witnessed-extern site `undo` (issue #2098)
#
# A `witnessed` extern DECLARES its own inverse, and the teardown accumulator
# registers that declared inverse itself on the `Ok` branch, so a call site
# may not spell a site `undo` — a second, competing inverse. The checker
# refuses it with code G4, category `witnessed` (issue #1963, `lower.
# _lower_effect_step`), guarded by `wit_name in env.witnessed_externs and
# undo_expr is not None`: the ACQUISITION's head naming a `witnessed` extern,
# and the site's `undo` slot being non-empty. Nothing else moves it.
#
# The model's `RevL.G4Witnessed` states that rule; the exporter carries one
# `SW` row per effect site whose acquisition head is a `witnessed` extern,
# with the two facts the rule reads — facts the export ALREADY holds for
# every modeled file, so no new fact kind is needed (the refusal is at
# LOWERING, so both refused documents parse and export in full):
#
#  * the head's classification, off the `EX` table's column — the same table
#    `lower`'s `witnessed_externs` is built from;
#  * the heads the site's `undo` spells, off the `I` row's inverse column,
#    already resolved through an inverse's indirections (issue #1792).
#
# The row is the rule ON THE CORPUS, NOT coverage of the checker's walk: a
# site the exporter never reaches exports no row, and no row assembled from
# the export can tell "the rule holds here" from "nothing was looked at".
# `sw_coverage` enforces what IS claimable — that the rule BITES on every row
# and that the corpus exercises both sides of it.

#: What the REFERENCE decided for each `SW` row: `(rel, comp, index) ->
#: (head, classification, the site's undo heads, holds)`. Read by
#: `sw_coverage`.
_SW_ROWS: dict = {}


def sw_rows(rel: str, comp: str, terms: list,
            extern_class_of: dict) -> list[str]:
    """The `SW` rows of one component: one per effect site whose acquisition
    head is a `witnessed` extern. `terms` are the component's
    `(index, kind, heads, inverse)` sites — the same tuples the `I` rows are
    built from, a bracket under an `if`/`else` arm of a provide method among
    them (issue #3339) — and `extern_class_of` is the file's `EX`
    classification table. A site of another kind, or one whose head is not a
    `witnessed` extern, emits nothing: this row's domain is the witnessed
    site, and the admitted twin (`put_w` with NO site `undo`) is IN it."""
    rows: list[str] = []
    for idx, kind, heads, inverse in terms:
        if kind != "effect" or not heads:
            continue
        head = heads[0]
        cls = extern_class_of.get(head)
        if cls != "witnessed":
            continue
        rows.append("\t".join(["SW", rel, comp, str(idx), head, cls,
                               ",".join(inverse)]))
    return rows


def _sw_holds(cls: str, undo: list) -> bool:
    """`RevL.G4Witnessed.legalB` at one row's columns, harness-spelled so
    that changing the model alone moves the model and the reference's `fail`
    becomes the harness's `missed-G4`. Polarity as for every other row: `ok`
    is the rule HOLDING (the witnessed site spells no `undo`) and `fail` is
    the rule VIOLATED."""
    return cls != "witnessed" or not undo


def sw_coverage() -> list[str]:
    """The non-vacuity ratchet for the `SW` row (issue #2098).

    THE RULE ON THE CORPUS, NOT COVERAGE OF THE SITE WALK — and this ratchet
    can only enforce the first half. What is enforced is that the rule BITES,
    on the one input the row carries that the file's TEXT does not fix — the
    site's `undo`:

      * every emitted row must be IN the row's domain (a non-empty head that
        the file's `EX` table classified `witnessed`), so a row that reached
        outside its domain is a finding and not a silent widening;
      * the verdict must FLIP when the `undo` the site spells is emptied —
        the mutation is the admitted twin's shape, and it is the mutation the
        corpus already contains (`ok_witnessed_effect_in_method.rvl`,
        `verified_method_effect/ok_witnessed.rvl`, `emit_py_corpus/witnessed.rvl`
        all reach a `witnessed` head with NO site `undo`), so the flip is not
        hypothetical;
      * the verdict must FLIP when the head's classification is mutated off
        `witnessed`, which is the other disjunct of the rule.

    A rule that returned a constant, or a row set that only ever said one
    thing, fails all three. The other half, that the checker's walk COVERS
    every witnessed site, is still unclaimed here and is not roadmap item 418
    step 9: that step's "after an operational semantics exists" is the
    precondition for stating such an obligation. Issue #2108 discharged it for
    the G9 walk alone (`RevL.G9Coverage`). What IS enforced elsewhere is that
    the rule reaches the checker's OWN refusal: a `G4`/`witnessed` refusal
    whose rows all say `ok` is `missed-G4` in `checker_alignment`, and fatal.
    Returns findings, treated as gate failures."""
    findings: list[str] = []
    if not _SW_ROWS:
        findings.append("sw coverage: no SW rows at all — the row would "
                        "decide nothing and agree vacuously")
        return findings
    for (rel, comp, idx), (head, cls, undo, holds) in sorted(
            _SW_ROWS.items()):
        where = f"{rel}:{comp}[{idx}]"
        if not head:
            findings.append(f"sw coverage: {where}: the row names no head")
        if cls != "witnessed":
            findings.append(
                f"sw coverage: {where}: the row is outside its own domain — "
                f"head {head!r} was classified {cls!r}, not 'witnessed'")
        if holds != (undo == []):
            findings.append(
                f"sw coverage: {where}: the reference decided "
                f"{'holds' if holds else 'violated'} but the site's undo is "
                f"{undo!r}")
        if not holds:
            if not _sw_holds(cls, []):
                findings.append(
                    f"sw coverage: {where}: emptying the site's undo does not "
                    "flip the verdict — the row is not reading the undo")
            if not _sw_holds("other", undo):
                findings.append(
                    f"sw coverage: {where}: reclassifying the head off "
                    "'witnessed' does not flip the verdict — the row is not "
                    "reading the classification")
    refused = [k for k, (_h, _c, _u, h) in _SW_ROWS.items() if not h]
    admitted = [k for k, (_h, _c, u, h) in _SW_ROWS.items() if h and not u]
    if not refused:
        findings.append("sw coverage: every SW row says `ok` — the corpus "
                        "never exercises the rule, so the row is vacuous")
    if not admitted:
        findings.append("sw coverage: no SW row reaches a `witnessed` head "
                        "with NO site undo — the `ok` side of the rule is "
                        "unexercised, so agreement on it proves nothing")
    if not findings:
        print(f"sw coverage: {len(_SW_ROWS)} SW rows over "
              f"heads={','.join(sorted({h for h, *_ in _SW_ROWS.values()}))}, "
              f"{len(refused)} violating and {len(admitted)} admitting, each "
              "flipping when the site's undo is emptied and when the head's "
              "classification is mutated off `witnessed` — the rule ON THE "
              "CORPUS (the sites the checker DISCOVERED), NOT coverage of the "
              "checker's site walk")
    return findings


# ------------------- compensation accompanies an emission (issue #2114)
#
# A5. `docs/rejections.md` called this guarantee BY CONSTRUCTION and argued no
# refusing example could exist, because `compensate` is an OPTIONAL slot
# (`DESIGN.md`: an emission "may declare" one). The slot is optional; the
# OBLIGATION is not. `ui_family.teardown_refusal`, called from `parser.py` at
# extern-declaration time over the declared `capabilities`, makes it mandatory
# the moment the emission is a computer-use one, off the registry table:
#
#  * a verb whose class is `compensatable` MUST fill its `compensate` slot
#    ("is compensatable, so extern `X` must declare `compensate`");
#  * a verb whose class has NO INVERSE (`irreversible`, `unknown`) MUST NOT
#    ("is irreversible, so extern `X` may not declare `compensate`").
#
# Both are raised with `code="G4"`, `category="reversibility"`. So the
# obligation is real and DECIDABLE — a finite check over declarations with no
# reach, the shape `G-COUNCIL-SPLIT` already implements — and the code the
# checker credits it to is its sibling G4's. The row below states that rule
# and the STATUS row records the code, instead of the guarantee sitting at
# `none` with "Unbuilt work" in Notes.
#
# The rule's DOMAIN is the declared capability token of an extern, and the
# class is REGISTRY-owned, not author-owned, so the exporter carries one `A5`
# row per (extern declaration, declared capability token) whose token the
# shipped registry classifies as a computer-use verb. A declaration with no
# capability token, or one whose token is outside the family (`db.insert`),
# emits no row: the rule does not reach it, which is `RevL.A5`'s
# `outside_the_family_is_out_of_the_row`.
#
# ONE HALF IS NOT ON THE EXPORT. The refusal is raised at PARSE, so a document
# that violates A5 produces NO FACTS AT ALL: it appears in the
# `REFUSED-AT-PARSE` census and nowhere else. A row assembled only from the
# export could therefore never say anything but `ok`, and would be vacuous in
# exactly the way `a5_coverage` refuses. That half is therefore read off the
# checker's REPORTED refusal — the same door the `INV` row takes for the
# lowering-time G4/inverse refusals — and it is what makes the row decide both
# polarities. `a5_coverage` requires both, and requires that the violating
# rows are exactly the ones the checker refused under `G4`/`reversibility`.
#
# The row is the rule ON THE CORPUS, NOT coverage of the checker's walk: an
# extern the exporter never reaches exports no row.

#: `ui_family.REVERSIBILITY`, restated — the `INV` row restates its tables the
#: same way. A widening of the shipped registry then moves the CHECKER alone,
#: and the disagreement surfaces as a finding in `a5_coverage` rather than
#: being absorbed into the reference by importing it.
_A5_REVERSIBILITY = {
    "screen.observe": "reversible",
    "ui.find": "reversible",
    "ui.text": "compensatable",
    "ui.click": "unknown",
    "ui.download": "irreversible",
}

#: `ui_family.NO_INVERSE`: the classes for which a declared inverse is a false
#: cleanliness claim.
_A5_NO_INVERSE = frozenset({"irreversible", "unknown"})

#: The class the rule makes mandatory.
_A5_COMPENSATABLE = "compensatable"

#: The `G4`/`reversibility` refusals the row could not read: `rel -> why`.
#: A finding, never a silent skip.
_A5_UNREADABLE: dict[str, str] = {}

#: What the REFERENCE decided for each `A5` row:
#: `(rel, extern, token) -> (class, has_compensate, holds)`. Read by
#: `a5_coverage`.
_A5_ROWS: dict = {}


def _a5_class(token: str) -> str | None:
    """`ui_family.reversibility` over the RESTATED table: parameters (item
    294) stripped, then the token's first two segments — a LADDER RUNG
    resolves to its VERB's class, so `ui.text.selector` cannot be more
    reversible than `ui.text`. `None` outside the family."""
    segments = token.split("(", 1)[0].split(".")
    if len(segments) < 2:
        return None
    return _A5_REVERSIBILITY.get(f"{segments[0]}.{segments[1]}")


def _a5_holds(cls: str | None, has_compensate: bool) -> bool:
    """`RevL.A5.legalB` at one row's columns, harness-spelled so that changing
    the model alone moves the model and the reference's `fail` becomes the
    harness's `missed-G4`. Polarity as for every other row: `ok` is the rule
    HOLDING (the `compensatable` declaration fills its `compensate` slot, or
    the class is one the rule does not reach) and `fail` is the rule VIOLATED.
    A class outside the family HOLDS: the rule does not reach it."""
    if cls == _A5_COMPENSATABLE:
        return has_compensate
    if cls in _A5_NO_INVERSE:
        return not has_compensate
    return True


#: The two sentences `ui_family.teardown_refusal` prints, and the direction
#: each names. Read off the checker's own refusal, like the `INV` row's three.
A5_REFUSAL_RE = re.compile(
    r"^`(?P<kind>[a-z]+)\[(?P<token>[^\]]+)\]` is (?P<cls>[a-z]+), so "
    r"extern `(?P<name>[^`]+)` (?P<direction>must|may not) declare "
    r"`compensate`$")


def a5_rows(rel: str, prog) -> list[str]:
    """The `A5` rows of one ACCEPTED file: one per (extern declaration,
    declared capability token) whose token the SHIPPED registry classifies as
    a computer-use verb. `has_compensate` is the declaration's own
    `compensate` slot, read the way `parser.extern_decl` reads it before it
    hands the answer to `teardown_refusal` (`compensate is not None`).

    The domain filter is the shipped registry's, deliberately, while the
    DECISION below is the restated table's: a widening of the registry then
    emits a row the reference calls out of domain, which `a5_coverage`
    reports, instead of being silently absorbed."""
    rows: list[str] = []
    for e in prog.externs:
        has = e.compensate is not None
        for token in (e.capabilities or ()):
            if ui_family.reversibility(token) is None:
                continue
            rows.append("\t".join(["A5", rel, e.name, token,
                                   "yes" if has else "no"]))
    return rows


def a5_refusal_rows(rel: str, err) -> list[str]:
    """The `A5` row one PARSE-REFUSED document contributes — the violating
    half, which the export cannot carry (see the section note).

    The refusal's own sentence names the token and the extern; the shipped
    registry says which of the two rules that token's class puts it under; and
    the sentence's direction has to AGREE with the registry, or the two halves
    of the checker have drifted and the row records a finding rather than
    deciding a shape it cannot read. The compensate column then follows from
    the rule the direction names: `must declare` is the column EMPTY,
    `may not declare` is the column FILLED."""
    info = classify(err)
    if info.get("code") != "G4" or info.get("category") != "reversibility":
        return []
    m = A5_REFUSAL_RE.match(info.get("message") or "")
    if m is None:
        _A5_UNREADABLE[rel] = (
            "the G4/reversibility refusal is not one of the two sentences "
            "`ui_family.teardown_refusal` prints")
        return []
    token, name = m.group("token"), m.group("name")
    direction = m.group("direction")
    cls = ui_family.reversibility(token)
    if cls is None:
        _A5_UNREADABLE[rel] = (
            f"the G4/reversibility refusal names the token {token!r}, which "
            "the shipped registry does not classify")
        return []
    if (cls == _A5_COMPENSATABLE) != (direction == "must"):
        _A5_UNREADABLE[rel] = (
            f"the refusal says {direction!r} for a token the shipped registry "
            f"classifies {cls!r}: the two halves of the checker disagree")
        return []
    return ["\t".join(["A5", rel, name, token,
                        "no" if direction == "must" else "yes"])]


def a5_coverage() -> list[str]:
    """The non-vacuity ratchet for the `A5` row (issue #2114).

    THE RULE ON THE CORPUS, NOT coverage of the checker's walk. What is
    enforced is that the rule BITES, in both directions, on the one input the
    row carries that the document's TEXT does not fix — whether the
    declaration's `compensate` slot is filled:

      * every emitted row must be IN the row's domain: the restated table must
        classify the row's token, so a row that reached outside the family is
        a finding and not a silent widening;
      * the restated table's own entries must be the shipped registry's, so a
        registry the checker widened alone cannot leave the reference behind;
      * the verdict must FLIP when the `compensate` column is emptied on a
        `compensatable` row and when it is filled on a NO-INVERSE row — the
        two mutations are the two rules, and they are the mutations the corpus
        already contains (`type_amount` with `compensate clear_amount()`, and
        `ui.click` with no `compensate` at all);
      * the verdict must FLIP when the class is mutated to `reversible`, which
        neither half reaches, so a row that returned a constant fails here;
      * the corpus must exercise BOTH polarities, and the `compensatable` half
        must be exercised SATISFIED as well as violated — agreement on a row
        set that only ever said `ok` proves nothing, and neither does one that
        only ever said `fail`;
      * every VIOLATING row must be a document the checker REFUSED under
        `G4`/`reversibility`: the violation is a parse-time refusal, and the
        only honest way to carry it is off the checker's own reported code. A
        violating row over a file the checker accepted would be `formal-strict`
        in `checker_alignment`; this is the other direction, stated here.

    Returns findings, treated as gate failures."""
    findings: list[str] = []
    for token, cls in sorted(_A5_REVERSIBILITY.items()):
        shipped = ui_family.reversibility(token)
        if shipped != cls:
            findings.append(
                f"a5 coverage: the restated table says {token!r} is {cls!r} "
                f"and the shipped registry says {shipped!r} — the reference "
                "has drifted from the checker")
    for rel, why in sorted(_A5_UNREADABLE.items()):
        findings.append(f"a5 coverage: {rel}: {why}")
    if not _A5_ROWS:
        findings.append("a5 coverage: no A5 rows at all — the row would "
                        "decide nothing and agree vacuously")
        return findings
    for (rel, name, token), (cls, has, holds) in sorted(_A5_ROWS.items()):
        where = f"{rel}:{name}[{token}]"
        if cls is None:
            findings.append(
                f"a5 coverage: {where}: the row is outside its own domain — "
                f"the restated table does not classify {token!r}")
            continue
        if holds != _a5_holds(cls, has):
            findings.append(
                f"a5 coverage: {where}: the reference decided "
                f"{'holds' if holds else 'violated'} but the declaration's "
                f"compensate column is {'filled' if has else 'empty'}")
        if not holds:
            if cls == _A5_COMPENSATABLE and not _a5_holds(cls, True):
                findings.append(
                    f"a5 coverage: {where}: filling the `compensate` slot does "
                    "not flip the verdict — the row is not reading the column")
            if cls in _A5_NO_INVERSE and not _a5_holds(cls, False):
                findings.append(
                    f"a5 coverage: {where}: emptying the `compensate` slot "
                    "does not flip the verdict — the row is not reading the "
                    "column")
            if not _a5_holds("reversible", has):
                findings.append(
                    f"a5 coverage: {where}: reclassifying the token as "
                    "`reversible` does not flip the verdict — the row is not "
                    "reading the class")
        if holds and cls == _A5_COMPENSATABLE and has                 and _a5_holds(cls, False):
            findings.append(
                f"a5 coverage: {where}: emptying the `compensate` slot on an "
                "admitted `compensatable` declaration does not flip the "
                "verdict — the row is not reading the column")
    refused = {k: x for k, x in _A5_ROWS.items() if not x[2]}
    admitted = {k: x for k, x in _A5_ROWS.items() if x[2]}
    satisfied = {k: x for k, x in admitted.items()
                 if x[0] == _A5_COMPENSATABLE and x[1]}
    if not refused:
        findings.append("a5 coverage: every A5 row says `ok` — the corpus "
                        "never exercises the rule, so the row is vacuous")
    if not satisfied:
        findings.append("a5 coverage: no admitted A5 row is a "
                        "`compensatable` declaration WITH its `compensate` "
                        "slot filled — the obligation's satisfied side is "
                        "unexercised, so agreement on it proves nothing")
    if not any(x[0] in _A5_NO_INVERSE for x in admitted.values()):
        findings.append("a5 coverage: no A5 row reaches a class with NO "
                        "INVERSE — the rule's other half is unexercised")
    for (rel, name, token), (_cls, _has, holds) in sorted(refused.items()):
        info = checker_code(rel)
        if info != ("G4", "reversibility"):
            findings.append(
                f"a5 coverage: {rel}: the row is VIOLATED on a file the "
                f"checker reports {info[0]!r}/{info[1]!r} — the violation of "
                "A5 is a parse-time G4/reversibility refusal, and a violating "
                "row over any other reported code is not this rule")
    if not findings:
        print(f"a5 coverage: {len(_A5_ROWS)} A5 rows over "
              f"tokens={','.join(sorted({t for _, _, t in _A5_ROWS}))}, "
              f"{len(refused)} violating and {len(admitted)} admitting "
              f"({len(satisfied)} of them `compensatable` WITH its "
              "`compensate` slot filled), each flipping when the `compensate` "
              "column moves and when the class moves off the rule — the rule "
              "ON THE CORPUS, and the violations are exactly the documents "
              "the checker refused under G4/reversibility")
    return findings



# ------------------------------- out of scope by kind (issue #1810)
#
# `out-of-fragment` collects refusals under a rule the model states no row
# about. Some are rules the model could carry (unbuilt work); others are out
# of scope BY KIND: the type checker, which STATUS.md places outside the
# guarantee backbone, and name resolution of declarations and of the
# lifecycle test DSL. The second kind is routed to an informational
# `out-of-scope` bucket by an explicit rule, never by a list of files, so
# `out-of-fragment` holds only unbuilt work.

#: The type-checker codes: out of scope whatever the message.
OUT_OF_SCOPE_CODES = frozenset({"T1", "T2", "T3"})

#: The uncoded (`REVL`) refusals that are name resolution, by message: the
#: lifecycle test DSL's names, and a declaration naming an unknown or
#: duplicate service.
OUT_OF_SCOPE_MESSAGES = (
    re.compile(r"is not a config field of "),
    re.compile(r"^`[^`]+` is already loaded$"),
    re.compile(r"^unknown lifecycle assertion `"),
    re.compile(r"^unknown component `"),
    re.compile(r"is not an operation of service "),
    re.compile(r"^unknown service `[^`]+` in `requires`"),
    re.compile(r"^duplicate service `"),
)


def out_of_scope(code: str, message: str) -> bool:
    """Whether a refusal is out of the model's scope by kind. A refusal with
    a guarantee code (anything but the type-checker codes and the uncoded
    `REVL`) never is."""
    if code in OUT_OF_SCOPE_CODES:
        return True
    return code == "REVL" and any(p.search(message) for p in OUT_OF_SCOPE_MESSAGES)


# ------------------------ three declaration rules (issue #1809)
#
# Prelude ordering (`isolate`, `intercept`, `handoff`, a `realms(...)` route
# and a model route precede every action), intercept target (an `intercept`
# names a required key, not a provision) and method in service (a named
# operation is one its service declares, A6). The model states each
# (`RevL.Prelude`); the exporter carries `PS` (the activation body as
# preludes and actions), `IT` (intercept targets) and `MC` (the operations a
# component names).

#: The statement kinds the checker's activation loop treats as preludes.
PRELUDE_KINDS = ("IsolateStmt", "InterceptStmt", "HandoffStmt", "RouteStmt",
                 "ModelRouteStmt")

#: The uncoded refusals these rows decide, matched by message.
PRELUDE_MESSAGE = "must precede every effect, emit, await, and provide"
INTERCEPT_MESSAGE = "`intercept` applies to required keys only"
#: The A6 refusal the `MS` row decides (A6 also covers arity and signature).
METHOD_MESSAGE = "is not a method of service"


def prelude_rows(rel: str, comp, op_calls: list, svc_of_key: dict) -> list[str]:
    """The `PS`, `IT` and `MC` rows of one component. `op_calls` are the
    (service, operation) crossings the component's statements resolve."""
    rows: list[str] = []
    for ord_, stmt in enumerate(comp.body):
        kind = "prelude" if type(stmt).__name__ in PRELUDE_KINDS else "action"
        rows.append("\t".join(["PS", rel, comp.name, str(ord_), kind]))
        if type(stmt).__name__ == "InterceptStmt":
            rows.append("\t".join(["IT", rel, comp.name, stmt.key]))
    ops = list(op_calls)
    for stmt in comp.body:
        if isinstance(stmt, ProvideStmt):
            svc = svc_of_key.get(stmt.key)
            if svc is not None:
                ops.extend((svc, pm.name) for pm in stmt.methods)
    for svc, meth in sorted(set(ops)):
        rows.append("\t".join(["MC", rel, comp.name, svc, meth]))
    return rows


def prelude_ok(steps: list[str]) -> bool:
    """The reference's prelude rule: no prelude after the first action."""
    seen_action = False
    for kind in steps:
        if kind == "action":
            seen_action = True
        elif seen_action:
            return False
    return True


# ------------------------------------------ async colour (issue #1808)
#
# The checker's A1 rules (`lower._admit_effect_async`, `_admit_emit_async`,
# the provide-method admission): a sync method, an unawaited step and a
# teardown slot may not reach an async operation, and an awaited step must.
# The model states them over SITES (`RevL.A1Async.SiteOK`); the exporter
# carries the async names (`AN`), one row per site with the heads it calls
# (`AS`), and each provide method's two colours (`AG`). The reach itself is
# the model's, over the `FN` call graph.

#: The A1 refusal the model cannot state: an arrow's type has no colour.
A1_ARROW_MESSAGE = "but its type carries no async color"
#: The uncoded signature refusal the `A1S` row decides.
A1_SIGNATURE_MESSAGE = "is not async but service"
#: The acquire-position refusal the `GAQ` row decides (issue #3838): the
#: sentence `lower._do_registering` raises for a let-effect bind inside a
#: provide-method body whose acquisition is none of `spawn`, a result-declared
#: host verb or a `witnessed` extern. The value and call twins of the rule
#: spell a different sentence and are not this row's.
ACQUIRE_POSITION_MESSAGE = ("only `spawn` may be acquired inside a "
                            "provide-method body")


def async_names(prog) -> list[str]:
    """The file's async names: async externs, and async service operations
    spelled `<Service>.<op>`."""
    names = {e.name for e in prog.externs if getattr(e, "async_", False)}
    for svc in prog.services:
        for meth, decl in svc.methods.items():
            if getattr(decl, "async_", False):
                names.add(f"{svc.name}.{meth}")
    return sorted(names)


class _AsyncCtx(NamedTuple):
    """What a site's heads resolve against."""
    requires: dict
    handles: dict
    psvc: dict
    aliases: dict


def _async_heads(node: object, ctx: _AsyncCtx) -> list[str]:
    """The heads a site calls, in first-call order: a bare-name callee as
    itself, a service operation reached through a requirement, a spawn
    handle or an alias as `<Service>.<op>`."""
    found: list[tuple[str, str, str]] = []
    walk_calls(node, found, "plain")
    out: list[str] = []
    for root, chain, _c in found:
        if not chain:
            name = root
        else:
            res = _resolve_emission(root, chain, ctx.requires, ctx.handles,
                                    ctx.psvc, ctx.aliases)
            if res is None:
                continue
            name = f"{res[0]}.{res[1]}"
        if name not in out:
            out.append(name)
    return out


def _slot_sites(stmts, ctx: _AsyncCtx, out: list) -> None:
    """The teardown slots of the effect and emit steps under `stmts`."""
    for node in _walk_nodes(stmts):
        if isinstance(node, (EffectStmt, LetEffect)) \
                and getattr(node, "undo", None) is not None:
            out.append(("undo", _async_heads(node.undo, ctx)))
        if isinstance(node, EmitStmt) \
                and getattr(node, "compensate", None) is not None:
            out.append(("compensate", _async_heads(node.compensate, ctx)))


def _walk_nodes(node):
    """Every AST node under `node`, outermost first."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        yield node
        for f in dataclasses.fields(node):
            yield from _walk_nodes(getattr(node, f.name))
    elif isinstance(node, (list, tuple)):
        for x in node:
            yield from _walk_nodes(x)


def async_rows(rel: str, comp, ctx: _AsyncCtx, svc_objs: dict,
               psvc: dict) -> list[str]:
    """The `AS` and `AG` rows of one component."""
    sites: list[tuple[str, list[str]]] = []
    for stmt in comp.body:
        if isinstance(stmt, ProvideStmt):
            continue
        if isinstance(stmt, (EffectStmt, LetEffect)):
            heads = _async_heads(stmt.acquire, ctx)
            for h in _async_heads(getattr(stmt, "setup", None), ctx):
                if h not in heads:
                    heads.append(h)
            sites.append(("effectAwait" if stmt.is_async else "effect", heads))
        elif isinstance(stmt, EmitStmt):
            sites.append(("emitAwait" if stmt.is_async else "emit",
                          _async_heads(stmt.expr, ctx)))
        _slot_sites([stmt], ctx, sites)
    sigs: list[str] = []
    for stmt in comp.body:
        if not isinstance(stmt, ProvideStmt):
            continue
        svc = svc_objs.get(psvc.get(comp.name, {}).get(stmt.key))
        for pm in stmt.methods:
            decl = svc.methods.get(pm.name) if svc is not None else None
            if decl is None:
                continue
            declared = bool(getattr(decl, "async_", False))
            sites.append(("asyncMethod" if declared else "syncMethod",
                          _async_heads(pm.body, ctx)))
            _slot_sites(pm.body, ctx, sites)
            sigs.append("\t".join([
                "AG", rel, comp.name, f"{stmt.key}.{pm.name}",
                "async" if declared else "sync",
                "async" if getattr(pm, "async_", False) else "sync"]))
    rows = ["\t".join(["AS", rel, comp.name, str(i), kind, ",".join(heads)])
            for i, (kind, heads) in enumerate(sites)]
    return rows + sigs


def async_reaching(names: set[str], graph: dict[str, list[str]]) -> set[str]:
    """The reference's reach: the names that are async or call, through the
    `fn` graph, one that is. A true fixed point."""
    reached = set(names)
    changed = True
    while changed:
        changed = False
        for fn, callees in graph.items():
            if fn not in reached and any(c in reached for c in callees):
                reached.add(fn)
                changed = True
    return reached


def async_site_ok(kind: str, reaches: bool) -> bool:
    """The reference's A1 rule for one site."""
    if kind in ("effectAwait", "emitAwait"):
        return reaches
    if kind == "asyncMethod":
        return True
    return not reaches


def checker_refusal(rel: str) -> RevlError | None:
    """The shipped checker's `RevlError` on one corpus file, or `None` when it
    accepts.

    The same door `checker_message` and `checker_code` take — `compile_files`,
    so a `use`, an extern body file, a `ref` and an `asset` all resolve
    against the file's own directory and the search path — asked separately
    because the error OBJECT carries what neither of those two returns: the
    walk a taint refusal discovered, on `navigate.refused` and in the hint
    (`g9_rows`, issue #1811 group 2)."""
    try:
        compile_files([str(REPO / rel)])
        return None
    except RevlError as e:
        return e


def checker_message(rel: str) -> str:
    """The shipped checker's refusal message on one corpus file, or ""."""
    try:
        compile_files([str(REPO / rel)])
        return ""
    except RevlError as e:
        return e.message


# ---------------------------------------- declared access (issues #1807, #2744)
#
# The checker refuses a call head whose root names no declared requirement
# (G1, "`db` is not a declared requirement of C"). The model states the rule
# PER SCOPE (`RevL.G1Access.ScopeAccessOK`, issue #2744): a scope is the
# activation, or one provide method `<key>.<method>`, and a root it uses is
# `bound` (a binding of THAT scope), `callable`, `imported`, `host` or `ctor`
# (what the FILE alone resolves it to), `declared` (a requirement) or
# `undeclared`. The CLASSIFICATION belongs to the model: the exporter ships
# facts, the oracle and the reference each classify, and the class of every
# root is compared.
#
#   GAS  <file> <comp> <scope>                a scope of the component
#   GAU  <file> <comp> <scope> <root> <kind>  a root the scope uses, with what
#                                             the file alone resolves it to
#                                             (none | callable | imported |
#                                             host | ctor | key)
#   GAL  <file> <comp> <scope> <name>         a name the scope itself binds
#
# `key` is an `intercept` target, which only a requirement can resolve.
# Verdicts (the oracle's output, not export rows):
#
#   G1R  <file> <comp> <scope> <root> class=<class>   the class of each root
#   G1S  <file> <comp> <scope> access=ok|fail         no root is undeclared
#   G1   <file> <comp> access=ok|fail                 every scope is `ok`
#
# Binding is read per SCOPE and not per statement (see `G1_KeyAccess.lean`):
# a name bound anywhere in a scope, in a nested block included, counts for the
# whole scope, and an activation binding made before a `provide` block counts
# for that block's methods.

#: The builtin constructors every program can name.
_BUILTIN_CTORS = frozenset({"Ok", "Err", "Some", "None"})

#: Binding forms whose `name`/`bind` puts a local in view.
_BINDING_NODES = ("LetStmt", "LetEffect", "ForStmt", "LetApprovalStmt",
                  "StreamIterStmt", "CallStmt")


def _bound_names(nodes) -> set[str]:
    """Every name a binding puts in view anywhere in `nodes`, a statement or
    a list of statements: `let`, `var`, `let ... = effect`, a loop or stream
    binder, an approval, an arrow's parameters and a `match` arm's binder.
    Read per SCOPE, not per statement (see `G1_KeyAccess.lean`)."""
    out: set[str] = set()

    def walk(node) -> None:
        if node is None or isinstance(node, (str, int, float, bool)):
            return
        kind = type(node).__name__
        if kind in _BINDING_NODES:
            for attr in ("name", "bind"):
                value = getattr(node, attr, None)
                if isinstance(value, str):
                    out.add(value)
        if kind == "LetPatternStmt":
            _pattern_names(getattr(node, "pattern", None), out)
        if isinstance(node, ExprArrow):
            out.update(node.params)
        if isinstance(node, ExprMatch):
            for arm in node.arms:
                if len(arm) > 1 and isinstance(arm[1], str):
                    out.add(arm[1])
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for f in dataclasses.fields(node):
                walk(getattr(node, f.name))
        elif isinstance(node, (list, tuple)):
            for x in node:
                walk(x)

    walk(nodes)
    return out


def _pattern_names(pattern, out: set[str]) -> None:
    """The names a destructuring pattern binds."""
    if isinstance(pattern, str):
        out.add(pattern)
    elif dataclasses.is_dataclass(pattern) and not isinstance(pattern, type):
        for f in dataclasses.fields(pattern):
            _pattern_names(getattr(pattern, f.name), out)
    elif isinstance(pattern, (list, tuple)):
        for x in pattern:
            _pattern_names(x, out)


def _file_root_kinds(prog) -> dict[str, str]:
    """What the FILE alone resolves a root to, without a requirement and
    whatever a scope binds: a module `fn` or `extern` (`callable`), a host
    family (`host`), a name or namespace a `use` imports (`imported`), and a
    type or variant constructor (`ctor`). The exporter reads the file; a name a
    file gives two readings takes the last of constructor, imported, host and
    callable, which the corpus checks only through admit versus refuse."""
    kinds: dict[str, str] = {}
    for name in _BUILTIN_CTORS:
        kinds[name] = "ctor"
    for td in prog.type_decls:
        kinds[td.name] = "ctor"
        for case in td.cases or ():
            kinds[case.name] = "ctor"
    for use in prog.uses:
        for name in use.names or ():
            kinds[name] = "imported"
        if use.alias:
            kinds[use.alias] = "imported"
    for name in _HOST_CALLABLES:
        kinds[name] = "host"
    for name in {f.name for f in prog.fn_decls} | {e.name for e in prog.externs}:
        kinds[name] = "callable"
    return kinds


#: What the REFERENCE classified for each scope, as `(file, comp, scope) ->
#: {root: class}`. Filled by `reference_from_tsv`, read by `access_coverage`,
#: so the ratchet reads the reference's own classification and not the
#: exporter's.
_ACCESS_CLASSES: dict = {}


def _value_names(node) -> set[str]:
    """The root of every name read in `node` (`ExprVar`), dotted names by
    their first segment."""
    out: set[str] = set()

    def walk(n) -> None:
        if n is None or isinstance(n, (str, int, float, bool)):
            return
        if isinstance(n, ExprVar):
            out.add(n.name.partition(".")[0])
            return
        if dataclasses.is_dataclass(n) and not isinstance(n, type):
            for f in dataclasses.fields(n):
                walk(getattr(n, f.name))
        elif isinstance(n, (list, tuple)):
            for x in n:
                walk(x)

    walk(node)
    return out


# ----------------------------- block scope (issue #3838)
#
# The checker resolves a name WHERE IT IS READ, against the bindings in view
# there: a binding counts from its own statement onward, inside its own block
# and the blocks nested in it, and nowhere else (a `let` inside an `if` arm
# leaves scope when the arm ends; a use before its binding is refused). The
# first two slices read binding per SCOPE with nested blocks included, which
# admitted the read-after-the-arm shape; the corpus carried no such file
# until issue #3838's fixtures did, and the refusal was the fatal missed-G1.
# The export therefore walks each scope as an ordered EVENT STREAM (GEV rows)
# instead of pooling its bindings, and the model folds the stream:
#
#   GEV <file> <comp> <scope> <ord> <kind> <name>
#       kind is `enter`/`leave` (a block opens/closes; name is `-`), `bind`
#       (a name enters the top block's bindings) or `use` (a root is read).
#       `ord` is the event's index in the scope's walk, so the stream is
#       ordered. A use is IN VIEW when its root sits in some block of the
#       stack at that point; the classification (`_g1_event_class`) is the
#       model's, folded from these facts by the reference and the oracle.

def _g1_walk_expr(node, emit) -> None:
    """The uses of one expression, in walk order. An arrow's parameters and
    a `match` arm's binder bind inside their own block only, so those open
    enter/leave pairs of their own; every other node is walked generically,
    the same ground `_value_names` and `walk_calls` cover."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, ExprVar):
        root = node.name.partition(".")[0]
        if root and root != "config" and not root.startswith("@"):
            emit("use", root)
        return
    if isinstance(node, ExprCall):
        route = _route_values(node.callee)
        if route is not None:
            root = route[0]
            if root and root != "config" and not root.startswith("@"):
                emit("use", root)
        _g1_walk_expr(node.callee, emit)
        for a in node.args or ():
            _g1_walk_expr(a, emit)
        return
    if isinstance(node, ExprArrow):
        emit("enter", "-")
        for p in node.params or ():
            emit("bind", p)
        _g1_walk_expr(node.body, emit)
        emit("leave", "-")
        return
    if isinstance(node, ExprMatch):
        _g1_walk_expr(node.scrutinee, emit)
        for arm in node.arms or ():
            emit("enter", "-")
            if len(arm) > 1 and isinstance(arm[1], str):
                emit("bind", arm[1])
            if len(arm) > 2:
                _g1_walk_expr(arm[2], emit)
            emit("leave", "-")
        return
    if type(node).__name__ == "ExprBlockArm":
        emit("enter", "-")
        _g1_walk_stmts(getattr(node, "stmts", None), emit)
        _g1_walk_expr(getattr(node, "tail", None), emit)
        emit("leave", "-")
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _g1_walk_expr(getattr(node, f.name), emit)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _g1_walk_expr(x, emit)


def _g1_walk_stmts(stmts, emit, intercept_keys=()) -> None:
    for st in stmts or ():
        _g1_walk_stmt(st, emit, intercept_keys)


def _g1_walk_stmt(st, emit, intercept_keys=()) -> None:
    """One statement as the checker's name resolution walks it: the uses of
    the statement's own expressions first, then the binding it introduces,
    and a block opener wraps its arms/bodies in enter/leave pairs."""
    kind = type(st).__name__
    if kind == "IfStmt":
        _g1_walk_expr(getattr(st, "cond", None), emit)
        for arm in (getattr(st, "then", None), getattr(st, "otherwise", None)):
            if arm is None:
                continue
            emit("enter", "-")
            _g1_walk_stmts(arm, emit, intercept_keys)
            emit("leave", "-")
        return
    if kind == "WhileStmt":
        _g1_walk_expr(getattr(st, "cond", None), emit)
        emit("enter", "-")
        _g1_walk_stmts(getattr(st, "body", None), emit, intercept_keys)
        emit("leave", "-")
        return
    if kind == "ForStmt":
        _g1_walk_expr(getattr(st, "iterable", None), emit)
        emit("enter", "-")
        bind = getattr(st, "bind", None)
        if isinstance(bind, str):
            emit("bind", bind)
        _g1_walk_stmts(getattr(st, "body", None), emit, intercept_keys)
        emit("leave", "-")
        return
    if kind == "StreamIterStmt":
        _g1_walk_expr(getattr(st, "subject", None), emit)
        emit("enter", "-")
        bind = getattr(st, "bind", None)
        if isinstance(bind, str):
            emit("bind", bind)
        _g1_walk_stmts(getattr(st, "body", None), emit, intercept_keys)
        emit("leave", "-")
        return
    if kind == "CallStmt":
        for a in getattr(st, "args", None) or ():
            _g1_walk_expr(a, emit)
        key = getattr(st, "key", None)
        if isinstance(key, str) and key and key != "config" \
                and not key.startswith("@"):
            emit("use", key)
        bind = getattr(st, "bind", None)
        if isinstance(bind, str):
            emit("bind", bind)
        return
    if kind == "InterceptStmt":
        # an intercept target is a `key` use of the ACTIVATION scope only,
        # and only when it names no provision (access_rows' own rule)
        key = getattr(st, "key", None)
        if isinstance(key, str) and key in intercept_keys:
            emit("use", key)
        for f in dataclasses.fields(st):
            if f.name not in ("key", "line"):
                _g1_walk_expr(getattr(st, f.name), emit)
        return
    if kind in ("LetEffect", "EffectStmt"):
        # A bracket's own walk order (the checker lowers it the same way):
        # the `setup` statements open a block whose bindings stay in view
        # through the acquisition (the checker restores the outer locals only
        # AFTER lowering the acquire) and drop when the block closes; the
        # binding itself is registered after the acquisition and IS in view
        # in the site `undo`: the own-undo exemption (`let store = effect
        # Map.new() undo store.drop()` names its own handle there).
        setup = getattr(st, "setup", None) or ()
        if setup:
            emit("enter", "-")
            _g1_walk_stmts(setup, emit, intercept_keys)
            _g1_walk_expr(getattr(st, "acquire", None), emit)
            emit("leave", "-")
        else:
            _g1_walk_expr(getattr(st, "acquire", None), emit)
        if kind == "LetEffect":
            bind = getattr(st, "bind", None)
            if isinstance(bind, str):
                emit("bind", bind)
        _g1_walk_expr(getattr(st, "undo", None), emit)
        return
    # generic: every field as an expression (the ground `_value_names`
    # covers), then the binding the statement introduces, after its uses
    binds: list[str] = []
    if kind in _BINDING_NODES and kind != "ForStmt":
        for attr in ("name", "bind"):
            value = getattr(st, attr, None)
            if isinstance(value, str):
                binds.append(value)
    pattern_names: set[str] = set()
    if kind == "LetPatternStmt":
        _pattern_names(getattr(st, "pattern", None), pattern_names)
    for f in dataclasses.fields(st):
        if f.name in ("name", "bind", "pattern", "line"):
            continue
        _g1_walk_expr(getattr(st, f.name), emit)
    for name in sorted(pattern_names):
        emit("bind", name)
    for name in binds:
        emit("bind", name)


def _top_level_binds(stmts) -> set[str]:
    """The names a scope's DIRECT statements bind (block scope, issue #3838):
    a `let`/`var`/`let … = effect` at the scope's top level, a destructuring
    pattern, an approval or call result bind. A loop or stream binder binds
    its BODY block, not the top level, so it is not here; the GEV stream
    carries it inside that block's enter/leave."""
    out: set[str] = set()
    for st in stmts or ():
        kind = type(st).__name__
        if kind in ("ForStmt", "StreamIterStmt"):
            continue
        if kind in _BINDING_NODES:
            for attr in ("name", "bind"):
                value = getattr(st, attr, None)
                if isinstance(value, str):
                    out.add(value)
        if kind == "LetPatternStmt":
            _pattern_names(getattr(st, "pattern", None), out)
    return out


def access_rows(rel: str, comp, scope_heads: dict[str, set[str]],
                file_kinds: dict[str, str]) -> list[str]:
    """The `GAS`/`GAU`/`GAL`/`GEV` rows of one component, one group per scope.

    A scope uses the roots of its call heads and the names it reads in value
    position (`nope + v` in a provide body is refused as `nope` is not a
    declared requirement, issue #1699's block-arm fixture). `GAL` lists the
    names the scope's DIRECT statements bind (block scope, issue #3838); the
    full binding structure travels in the `GEV` event stream, which the
    verdict folds. A provide method also sees its parameters and the
    activation bindings made before its `provide` block, emitted as the
    stream's opening `bind` events; it does NOT see a name another method
    binds. An `intercept` target that is not a provision is a `key` use of
    the activation scope: a dependency key (Def. 30), which no binding
    shadows. One on a provision is a different refusal (issue #1809)."""
    provided = {key for key, _svc, _line in comp.provides}
    activation = [s for s in comp.body if not isinstance(s, ProvideStmt)]
    # (label, statements, GAL names, the stream's opening binds)
    scopes: list[tuple[str, list, set[str], list[str]]] = []
    seen: list = []   # the activation statements before the current provide
    for stmt in comp.body:
        if isinstance(stmt, ProvideStmt):
            before = _bound_names(seen)
            for pm in stmt.methods:
                label = f"{stmt.key}.{pm.name}"
                opening = sorted(set(pm.params or ()) | before)
                scopes.append((label, pm.body or [],
                               _top_level_binds(pm.body) | set(pm.params or ())
                               | before, opening))
        else:
            seen.append(stmt)
    rows: list[str] = []
    if activation:
        scopes.insert(0, ("activation", activation,
                          _top_level_binds(activation), []))
    for label, stmts, bound, opening in scopes:
        roots = set(scope_heads.get(label, set())) | (_value_names(stmts)
                                                       - {"config"})
        uses: dict[str, str] = {}
        for root in sorted(roots):
            if not root or root.startswith("@"):
                continue  # a receiver written in place: its own heads are walked
            uses[root] = file_kinds.get(root, "none")
        intercept_keys: tuple[str, ...] = ()
        if label == "activation":
            intercept_keys = tuple(
                stmt.key for stmt in activation
                if type(stmt).__name__ == "InterceptStmt"
                and stmt.key not in provided)
            for key in intercept_keys:
                uses[key] = "key"
        rows.append("\t".join(["GAS", rel, comp.name, label]))
        for root, kind in sorted(uses.items()):
            rows.append("\t".join(["GAU", rel, comp.name, label, root, kind]))
        for name in sorted(bound):
            rows.append("\t".join(["GAL", rel, comp.name, label, name]))
        # the scope's sequential lexical walk (block scope, issue #3838)
        events: list[tuple[str, str]] = []

        def emit(kind: str, name: str) -> None:
            events.append((kind, name))

        for name in opening:
            emit("bind", name)
        _g1_walk_stmts(stmts, emit, intercept_keys)
        for ord_, (kind, name) in enumerate(events):
            rows.append("\t".join(["GEV", rel, comp.name, label,
                                   str(ord_), kind, name]))
    return rows


# ----------------------------- acquire position (issue #3838)
#
# Inside a provide-method body the checker admits a let-effect bind only when
# its acquisition is `spawn`, a result-declared host verb on a host local
# (item 397's compare-and-set), or a direct call to a `witnessed` extern (issue
# #3838's lift); anything else is refused G4/acquire, "only `spawn` may be
# acquired inside a provide-method body" (`lower._do_registering`). No model
# row covered that position rule, so the refusal of the issue-#3838 fixture
# was the fatal missed-G4. The export carries one fact per bind site the
# checker's walk reaches (the method's top level and its `if`/`else` arms at
# any depth; a `verified` bracket and a `while`/`for` body are refused before
# the site is reached, with a refusal that carries no guarantee code), with
# the acquisition head's class; the rule over the classes is the model's
# (`RevL.G4AcquirePosition`), folded by the reference and the oracle.
#
#   GAP <file> <comp> <scope> <ord> <head> <class>
#       class is `spawn`, `witnessed`, `host-result` or `other`.

#: The acquire-position classes a bind site in a provide-method body can carry.
ACQUIRE_POSITION_CLASSES = ("spawn", "witnessed", "host-result", "other")


def _host_locals_of(comp) -> dict[str, str]:
    """The host locals of one component as the checker records them
    (`env.host_locals`): a name an activation-body effect bracket binds to a
    host-family acquisition (`let store = effect Map.new() …`), mapped to its
    family (`Map`). A provide method sees the activation's host locals; a
    method body cannot create one (its acquisitions are refused before the
    binding exists)."""
    locals_: dict[str, str] = {}
    for stmt in comp.body:
        if isinstance(stmt, ProvideStmt):
            continue
        for node in (stmt,):
            stack = [node]
            while stack:
                cur = stack.pop()
                if isinstance(cur, LetEffect):
                    bind = getattr(cur, "bind", None)
                    acquire = getattr(cur, "acquire", None)
                    if isinstance(bind, str) and isinstance(acquire, ExprCall):
                        route = _route_values(acquire.callee)
                        if route is not None and route[0] in _HOST_CALLABLES:
                            locals_[bind] = route[0]
                if dataclasses.is_dataclass(cur) and not isinstance(cur, type):
                    for f in dataclasses.fields(cur):
                        stack.append(getattr(cur, f.name))
                elif isinstance(cur, (list, tuple)):
                    stack.extend(cur)
    return locals_


def _acquire_position_class(acquire, witnessed: set[str],
                            host_locals: dict[str, str]) -> tuple[str, str]:
    """One bind site's acquisition head and its acquire-position class,
    read the way `lower._do_registering` reads the lowered acquire: a
    `spawn` expression; a direct call to a `witnessed` extern; a call on a
    host local whose `family.method` the result column declares
    (`_HOST_RESULT_SIG`, today `Map.insert_if_absent`); anything else is
    `other`, which the checker refuses in this position."""
    if isinstance(acquire, SpawnExpr):
        return str(getattr(acquire, "component", "-")), "spawn"
    if isinstance(acquire, ExprCall):
        route = _route_values(acquire.callee)
        if route is not None:
            root, chain = route
            if not chain and root in witnessed:
                return root, "witnessed"
            if chain:
                family = host_locals.get(root)
                if family is not None \
                        and f"{family}.{chain}" in _HOST_RESULT_SIG:
                    return root, "host-result"
            return root, "other"
    return "-", "other"


def acquire_position_rows(rel: str, comp, extern_class_of: dict) -> list[str]:
    """The `GAP` rows of one component: one per let-effect bind site inside
    a provide-method body, at the method's top level and under its `if`/`else`
    arms at any depth, the reach of `lower._do_registering`. Facts only:
    which classes are legal here is the model's `RevL.G4AcquirePosition`."""
    witnessed = {name for name, cls in extern_class_of.items()
                 if cls == "witnessed"}
    host_locals = _host_locals_of(comp)
    rows: list[str] = []
    for stmt in comp.body:
        if not isinstance(stmt, ProvideStmt):
            continue
        for pm in stmt.methods:
            label = f"{stmt.key}.{pm.name}"
            sites: list[tuple[str, str]] = []

            def walk(stmts) -> None:
                for st in stmts or ():
                    kind = type(st).__name__
                    if kind == "LetEffect":
                        if not getattr(st, "verified", False):
                            sites.append(_acquire_position_class(
                                getattr(st, "acquire", None),
                                witnessed, host_locals))
                    elif kind == "IfStmt":
                        walk(getattr(st, "then", None))
                        walk(getattr(st, "otherwise", None))
                    # a `while`/`for` body is not entered: the checker
                    # refuses a bracket there before the position rule, with
                    # a refusal that carries no guarantee code

            walk(pm.body)
            for ord_, (head, cls) in enumerate(sites):
                rows.append("\t".join(["GAP", rel, comp.name, label,
                                       str(ord_), head, cls]))
    return rows


# ----------------------------- declared-access COVERAGE (issue #2744)
#
# THE VISITING HALF OF G1, which the `G1` row above cannot state. G1 is
# enforced by name resolution DURING lowering (`lower.py`'s own guarantee map:
# "G1 undeclared access -> `_lower_postfix` name resolution"), so the walk that
# resolves roots is the lowering walk itself. `RevL.G1Coverage.coversAccessBodyB`
# states the obligation over `RevL.Syntax.Body`: every scope a body induces is
# opened, as many statements of it visited as the scope declares, and every
# declared parameter seeded
# into the scope's own environment. This section is the corpus half.
#
# THE TWO SIDES ARE INDEPENDENT OBSERVATIONS.
#
#   G1B <file> <comp> <stmts>
#       The component body's ACTIVATION, as the PARSE sees it: how many
#       statements the activation declares. `0` means the body has no
#       activation scope at all, which `Body.scopes` reads as no scope. Unlike
#       the G9 `GB` row, every non-provide statement counts: the lowering
#       walk dispatches `handoff`/`route` statements too, so it visits them
#       and has to be compared against a body that includes them.
#
#   G1P <file> <comp> <key> <method> <stmts> <params>
#       One provide method: the number of statements its body declares and
#       its declared parameter NAMES, comma-joined (empty string for none).
#       Names only, no qualifiers: for G1 every declared parameter is a local
#       of ITS OWN scope whatever origin it carries, which is exactly the
#       per-scope fact a component-wide classification cannot express.
#
#   G1W <file> <comp> <scope> <stmts> <params>
#       One scope the shipped checker's lowering ACTUALLY visited, recorded
#       while `compile_files` ran: the scope's label (`activation` or
#       `<provide key>.<method>`), how many of the scope's TOP-LEVEL
#       statements the lowering loop REACHED (recorded at the loop head,
#       before dispatch, so a dispatch that skips a reached statement is not
#       seen), and the parameter names it seeded into the scope's own
#       environment when it opened it. The rows are in `Body.scopes` order:
#       the activation scope first when it was visited, then the provide
#       scopes in the order the walk opened them. The checker accepts an
#       `emit` or an `if` after a `provide` block and then opens the provide
#       scope first, so the activation scope is moved to the front; nothing
#       else is reordered.
#
#       Statements inside an `if`/`while`/`for` body are lowered by the
#       scope's own recursion and are NOT counted a second time: the count is
#       per scope, at the granularity of the flat `Stmt` list `Body.scopes`
#       carries. That is the same subject the G9 row counts, and the
#       limitation is stated in `RevL.G1Coverage`'s docstring.
#
#   G1C <file> <comp> <scope> coverage=ok|fail
#       The oracle's OUTPUT, not an export row: `RevLOracle.g1covVerdicts`
#       prints `Walked.matches` per scope over `G1B`/`G1P`/`G1W`, out to the
#       longer of the two lists, so a walk that opened FEWER scopes than the
#       body still produces a NAMED `fail` for the missing one. That is the
#       per-scope projection of `coversAccessBodyB`, not the whole-walk Bool.
#
#   G1M <kind> <file> <comp> <walk>
#       The recorded walk (`as-walked`) and its four shortenings (`drop`,
#       `bump`, `strip`, `extra`, `_g1_shortenings`), one row each, the walk
#       as `label|count|params` joined by `;`. The oracle answers each with
#       `G1CM <kind> <file> <comp> covers=ok|fail`, the whole-walk
#       `RevLOracle.accessCoverageRowB` the bridge theorem is about, and the
#       ratchet requires `ok` on a recorded walk and `fail` under each
#       shortening from the LEAN side, not only from the Python one.
#
# THE PRIVATE SEAM THIS PINS. The checker has no separate access-walk function
# to wrap the way the G9 row wraps `taint._walk_component_methods`: the walk
# IS `_lower_component`'s `_dispatch_action` and `_lower_provide`'s statement
# loop, which call `lower._note_access_visit` / `lower._note_access_scope`
# while a log is installed. The recorder below installs that log for ONE
# `compile_files` call and reads it back, so a moved or renamed call site
# leaves the log short; that is the harness's OWN blind spot, filed under
# `missed-G1-coverage-observation` and never as a coverage disagreement.
#
# WHAT THIS ROW IS NOT. It is not the rule (`RevL.G1Access`, the `G1` verdict)
# and not yet the per-scope ROOT classification: the exporter still classifies
# a root as local, callable, import, host family or constructor component-wide
# (the issue's second slice). The parameter conjunct is that slice's observable
# precondition, not the slice itself. It is also not a proof about Python: no
# Lean theorem can be, and the theorem's docstring says so.

#: One component's coverage obligation as the export carries it:
#: `rel -> [(component, body scopes, walk scopes)]`, each scope a
#: `(label, statement count, [param name, ...])` triple. Read by
#: `g1coverage_coverage`.
_G1_COVERAGE_ROWS: dict = {}

#: How the observation pass classified the corpus. Read by
#: `g1coverage_coverage` so a corpus that stopped being OBSERVED fails the
#: ratchet instead of passing it vacuously.
_G1_COVERAGE_CENSUS: dict = {}

#: Files where the parse says a component has scopes and the recorder captured
#: NONE of them: the harness's own blind spot, bucketed as
#: `missed-G1-coverage-observation` and never as `missed-G1-coverage`.
_G1_UNOBSERVED: dict = {}

#: Files whose walk covers their bodies, filled by `checker_alignment` and
#: printed as a second axis (a coverage agreement is not a bucket: the chain
#: above already gives every file one).
_G1_COVERED: list = []


def g1_body_scopes(rel: str, prog) -> tuple[dict, list[str]]:
    """The scopes of every component body in `prog`, as the PARSE sees them:
    `{component: [(label, stmts, [param name, ...])]}` in
    `RevL.Syntax.Body.scopes` order, the activation first and only when it
    has a statement, then one scope per provide method, in declaration order.

    Independent of the walk: nothing here reads the checker's output, so the
    two sides of the comparison can only agree by the checker actually
    lowering the body."""
    out: dict = {}
    problems: list[str] = []
    for c in prog.components:
        if not isinstance(c, ComponentDecl):
            continue
        scopes: list = []
        act = [s for s in c.body if not isinstance(s, ProvideStmt)]
        if act:
            scopes.append(("activation", len(act), []))
        for stmt in c.body:
            if not isinstance(stmt, ProvideStmt):
                continue
            for m in stmt.methods:
                scopes.append((f"{stmt.key}.{m.name}", len(m.body or []),
                               list(m.params or [])))
        labels = [s[0] for s in scopes]
        if len(set(labels)) != len(labels):
            problems.append(
                f"{rel}/{c.name}: scopes {labels} are not distinct, so a "
                "per-scope verdict could not name one")
            continue
        out[c.name] = scopes
    return out, problems


@contextlib.contextmanager
def _access_observation():
    """Install the checker's access-walk log for one compile.

    Both the log and the module attribute are restored on the way out,
    including when the compile refuses. `_ACCESS_WALK` is None in production,
    so the only thing this context manager changes is the duration of ONE
    `compile_files` call."""
    saved = lower._ACCESS_WALK
    log: list = []
    lower._ACCESS_WALK = log
    try:
        yield log
    finally:
        lower._ACCESS_WALK = saved


def _access_walk_scopes(observed: dict) -> list:
    """The walk's scopes for one component as `(label, statement count,
    parameter names)` triples, in the order `Body.scopes` defines: the
    activation scope first when the walk visited an activation statement,
    then the provide scopes in the order the checker opened them.

    The checker's own opening order is NOT the model's order on every
    admitted body. It refuses an `effect`, a `let`-effect or a `timer` after a
    `provide` block, but it accepts an `emit` or an `if` there, and the
    lowering loop then opens the provide scope before it visits that
    activation statement. Comparing that raw order would print `fail` on both
    scopes of a correct walk. Moving the activation scope to the front is the
    one reordering applied: it is the order the model defines, and the
    provide scopes keep the order the checker opened them in, so the label
    conjunct still reads them as walked."""
    act = [("activation", v["stmts"], list(v["params"]))
           for label, v in observed.items() if label == "activation"]
    rest = [(label, v["stmts"], list(v["params"]))
            for label, v in observed.items() if label != "activation"]
    return act + rest


def g1coverage_rows(rel: str, prog) -> list[str]:
    """The `G1B`/`G1P`/`G1W` rows of one modeled file (issue #2744).

    `G1B`/`G1P` come from the parse; `G1W` from a real `compile_files` run
    with the lowering walk's log installed. Also fills `_G1_COVERAGE_ROWS`
    (the per-component comparison the ratchet re-runs under shortening) and
    `_G1_COVERAGE_CENSUS`/`_G1_UNOBSERVED`.

    A file the checker REFUSES emits no row: the walk that would have been
    observed did not complete, so the row has no subject. That is counted,
    not dropped, and it is NOT a coverage failure."""
    body, problems = g1_body_scopes(rel, prog)
    problems = [f"{rel}: {p}" for p in problems]
    if not body:
        return []
    with _access_observation() as log:
        try:
            compile_files([str(REPO / rel)])
        except RevlError:
            _G1_COVERAGE_CENSUS["refused"] = (
                _G1_COVERAGE_CENSUS.get("refused", 0) + 1)
            return []
    _G1_COVERAGE_CENSUS["checked"] = (
        _G1_COVERAGE_CENSUS.get("checked", 0) + 1)
    walk: dict = {}
    for kind, comp, scope, params in log:
        if comp not in body:
            # a component the parse does not carry (a `use`d module's or a
            # name this file never declared): not this row's subject
            continue
        if kind == "scope":
            _G1_COVERAGE_CENSUS["scope_opens"] = (
                _G1_COVERAGE_CENSUS.get("scope_opens", 0) + 1)
        elif scope == "activation":
            _G1_COVERAGE_CENSUS["activation_visits"] = (
                _G1_COVERAGE_CENSUS.get("activation_visits", 0) + 1)
        entry = walk.setdefault(comp, {})
        if kind == "scope":
            entry.setdefault(scope, {"stmts": 0, "params": list(params)})
        else:
            cur = entry.setdefault(scope, {"stmts": 0, "params": []})
            cur["stmts"] += 1
    if not any(walk.get(comp) for comp in body):
        # The checker accepted the file and the lowering walk left no scope
        # at all: the instrument did not fire, not the checker skipping.
        _G1_COVERAGE_CENSUS["no_walk"] = (
            _G1_COVERAGE_CENSUS.get("no_walk", 0) + 1)
        if any(scopes for scopes in body.values()):
            _G1_UNOBSERVED[rel] = (
                "the parse gives the file's components scopes and the "
                "lowering recorder captured none")
        return []
    _G1_COVERAGE_CENSUS["active"] = (
        _G1_COVERAGE_CENSUS.get("active", 0) + 1)
    _G1_COVERAGE_CENSUS["scopes"] = _G1_COVERAGE_CENSUS.get("scopes", 0) + sum(
        len(v) for v in walk.values())

    rows: list[str] = []
    per_file: list = []
    for comp in body:
        scopes = body[comp]
        observed = walk.get(comp, {})
        if scopes and not observed:
            _G1_UNOBSERVED[rel] = (
                f"the parse gives {comp} {len(scopes)} scope(s) and the "
                "lowering recorder captured none")
        act = next((n for lb, n, _p in scopes if lb == "activation"), 0)
        rows.append("\t".join(["G1B", rel, comp, str(act)]))
        for label, n, params in scopes:
            if label == "activation":
                continue
            key, _, method = label.partition(".")
            rows.append("\t".join(["G1P", rel, comp, key, method, str(n),
                                   ",".join(params)]))
        ordered = _access_walk_scopes(observed)
        for label, n, params in ordered:
            rows.append("\t".join(["G1W", rel, comp, label, str(n),
                                   ",".join(params)]))
        if ordered:
            # the same walk, as recorded and under each shortening, for the
            # Lean oracle to decide with `accessCoverageRowB` (the ratchet
            # requires the Lean verdict to flip, not only the Python one)
            for kind, mutated in _g1_shortenings(ordered):
                rows.append("\t".join(["G1M", kind, rel, comp,
                                       _g1_walk_field(mutated)]))
        per_file.append((comp, scopes, ordered))
    _G1_COVERAGE_ROWS[rel] = per_file
    _G1_COVERAGE_CENSUS["components"] = (
        _G1_COVERAGE_CENSUS.get("components", 0) + len(per_file))
    _G1_COVERAGE_CENSUS.setdefault("findings", []).extend(problems)
    return rows


def _g1_covers(body: list, walk: list) -> list[tuple[str, str]]:
    """`RevL.G1Coverage.coversAccessB` at the carried columns, respelled in
    Python so the reference's verdict is an INDEPENDENT recomputation of the
    three conjuncts the theorem names, label, statement count and declared
    parameters, out to the longer of the two lists, so a walk that opened
    FEWER scopes still yields a named `fail` for the missing one."""
    out: list[tuple[str, str]] = []
    for i in range(max(len(body), len(walk))):
        s = body[i] if i < len(body) else None
        w = walk[i] if i < len(walk) else None
        label = (s[0] if s is not None else (w[0] if w is not None else ""))
        ok = (s is not None and w is not None and w[0] == s[0]
              and w[1] == s[1] and w[2] == s[2])
        out.append((label, "ok" if ok else "fail"))
    return out


#: The kinds of `G1M` row, in export order: the walk as recorded (the
#: positive control, the Lean oracle must print `ok` on it) and its four
#: shortenings (each must make the Lean oracle print `fail` somewhere).
G1_SHORTENINGS = ("as-walked", "drop", "bump", "strip", "extra")


def _g1_shortenings(walk: list) -> list[tuple[str, list]]:
    """The recorded walk and its four shortenings, `(kind, walk)` in
    `G1_SHORTENINGS` order: drop the first scope, bump every visited count,
    strip every scope's last parameter, add a scope the body does not have.
    ONE definition, so the Python ratchet and the `G1M` rows the Lean oracle
    decides mutate the same walk the same way."""
    return [
        ("as-walked", list(walk)),
        ("drop", walk[1:]),
        ("bump", [(lb, n + 1, p) for lb, n, p in walk]),
        ("strip", [(lb, n, p[:-1]) for lb, n, p in walk]),
        ("extra", walk + [("activation", 1, [])]),
    ]


def _g1_walk_field(walk: list) -> str:
    """One walk as a single `G1M` column: `label|count|params` per scope,
    `;`-joined, parameters `,`-joined, the empty walk the empty column. A
    label is `key.method` and a key may be namespaced (`acme::greeter`), so
    `:` is NOT a safe separator; `|` and `;` are checked rather than assumed
    absent, and a label or parameter carrying one stops the run."""
    for lb, _n, ps in walk:
        for part in (lb, *ps):
            if "|" in part or ";" in part or (part != lb and "," in part):
                raise SystemExit(
                    f"differential oracle: G1 walk label or parameter {part!r} "
                    "carries a G1M separator")
    return ";".join(f"{lb}|{n}|{','.join(p)}" for lb, n, p in walk)


def _g1_lean_mutant_verdicts(formal_text: str) -> dict:
    """The Lean oracle's `G1CM <kind> <file> <comp> covers=ok|fail` rows:
    `RevLOracle.accessCoverageRowB`, the whole-walk Bool the bridge theorem
    is about, over each `G1M` row."""
    out: dict = {}
    for line in formal_text.splitlines():
        parts = line.split("\t")
        if parts[0] == "G1CM" and len(parts) == 5:
            out[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
    return out


def _g1_lean_findings(formal_text: str) -> list[str]:
    """The Lean half of the ratchet: every `G1M` row the export carried got
    a `G1CM` verdict, that verdict is the Python whole-walk verdict, the
    as-recorded walk prints `ok` somewhere and each shortening prints `fail`
    somewhere. An oracle that printed a constant fails here."""
    got = _g1_lean_mutant_verdicts(formal_text)
    findings: list[str] = []
    missing: list = []
    differ: list = []
    oks = {k: 0 for k in G1_SHORTENINGS}
    fails = {k: 0 for k in G1_SHORTENINGS}
    for rel, per_file in sorted(_G1_COVERAGE_ROWS.items()):
        for comp, body, walk in per_file:
            if not walk:
                continue
            for kind, mutated in _g1_shortenings(walk):
                want = ("ok" if all(v == "ok" for _lb, v
                                    in _g1_covers(body, mutated)) else "fail")
                lean = got.get((kind, rel, comp))
                if lean is None:
                    missing.append((kind, rel, comp))
                    continue
                if lean != want:
                    differ.append((kind, rel, comp, want, lean))
                (oks if lean == "ok" else fails)[kind] += 1
    if missing:
        findings.append(
            f"g1 coverage (Lean): {len(missing)} G1M row(s) got no G1CM "
            f"verdict from the oracle, e.g. {missing[:3]}")
    if differ:
        findings.append(
            f"g1 coverage (Lean): {len(differ)} G1CM verdict(s) differ from "
            f"the Python whole-walk verdict (kind, file, comp, python, lean), "
            f"e.g. {differ[:3]}")
    if not oks["as-walked"]:
        findings.append(
            "g1 coverage (Lean): the oracle printed `ok` on no recorded walk, "
            "so its `fail` under the shortenings proves nothing")
    for kind in G1_SHORTENINGS[1:]:
        if not fails[kind]:
            findings.append(
                f"g1 coverage (Lean): the {kind!r} shortening makes the Lean "
                f"oracle print `fail` on no walk, so the printed verdict does "
                f"not read what that shortening changes")
    if not findings:
        print(f"g1 coverage (Lean): {sum(oks.values()) + sum(fails.values())} "
              f"G1M walks decided by `accessCoverageRowB`, "
              f"{oks['as-walked']} recorded walks ok, fail under "
              + ", ".join(f"{k} {fails[k]}" for k in G1_SHORTENINGS[1:]))
    return findings


def _g1_params(field: str) -> list[str]:
    """One carried comma-joined parameter-NUMBER column as a list. The empty
    string is the empty list; an empty member stops the run rather than being
    dropped, so a malformed row cannot silently compare as fewer parameters."""
    if not field:
        return []
    out: list[str] = []
    for member in field.split(","):
        if not member:
            raise SystemExit(
                f"differential oracle: malformed G1 coverage parameter "
                f"{field!r}")
        out.append(member)
    return out


def g1coverage_coverage(formal_text: str | None = None) -> list[str]:
    """The non-vacuity ratchet for the `G1B`/`G1P`/`G1W`/`G1C` rows
    (issue #2744).

    COVERAGE OF THE ACCESS WALK, which is the half the `G1` verdict cannot
    state. The ratchet has to fail in each of these ways:

      * the corpus must EXERCISE the row, at least one component with a
        non-empty activation scope, at least one provide scope, and at least
        one provide scope declaring a parameter, and the observation must
        have RUN, so a corpus that stopped reaching the walk fails here
        instead of passing vacuously;
      * the observation must have SUCCEEDED for every component the parse
        says has scopes: a component with scopes and no recorded visit is
        `missed-G1-coverage-observation`, this harness's own blind spot; and
      * the verdict must FLIP under each of four SHORTENINGS of the recorded
        walk, drop a scope, bump a count, strip a parameter, and add a scope
        the body does not have. `RevL.G1Coverage` proves each shortening is a
        distinct way to fail; this is the corpus half, and a row that
        returned a constant fails all four. Given the oracle's output
        (`formal_text`), the same four shortenings, exported as `G1M` rows,
        must also make the LEAN oracle's `accessCoverageRowB` print `fail`,
        and the walk as recorded must make it print `ok`, so an oracle that
        printed a constant fails too (`_g1_lean_findings`).

    A verdict that comes out `fail` on the corpus, the walk genuinely having
    skipped a scope, is NOT reported here: it is `checker_alignment`'s
    `missed-G1-coverage` bucket. This ratchet is evidence the row BITES; the
    bucket is the row's verdict.

    Returns findings, treated as gate failures."""
    findings = [f"g1 coverage observation: {rel}: {why}"
                for rel, why in sorted(_G1_UNOBSERVED.items())]
    findings.extend(f"g1 coverage: {p}"
                    for p in _G1_COVERAGE_CENSUS.get("findings", []))
    if not _G1_COVERAGE_ROWS:
        findings.append("g1 coverage: no G1B/G1P/G1W rows at all, the row "
                        "would decide nothing and agree vacuously")
        return findings
    if not _G1_COVERAGE_CENSUS.get("active"):
        findings.append(
            "g1 coverage: the observation ran over no ACTIVE file, the "
            "lowering recorder captured nothing, so the row is its own blind "
            "spot")
        return findings
    if not _G1_COVERAGE_CENSUS.get("scopes"):
        findings.append(
            "g1 coverage: the observation recorded no SCOPE at all, the "
            "`lower._note_access_visit` seam this pins did not fire, so a "
            "`fail` row would be reporting a coverage failure that is really "
            "an instrument failure")
        return findings
    any_activation = any(
        any(lb == "activation" for lb, _n, _p in body)
        for per_file in _G1_COVERAGE_ROWS.values()
        for _c, body, _w in per_file)
    any_provide = any(
        any(lb != "activation" for lb, _n, _p in body)
        for per_file in _G1_COVERAGE_ROWS.values()
        for _c, body, _w in per_file)
    if any_activation and not _G1_COVERAGE_CENSUS.get("activation_visits"):
        findings.append(
            "g1 coverage: components declare activation statements but the "
            "`lower._note_access_visit` activation call site recorded none, "
            "an instrument failure, not a walk that skipped them")
    if any_provide and not _G1_COVERAGE_CENSUS.get("scope_opens"):
        findings.append(
            "g1 coverage: components declare provide scopes but the "
            "`lower._note_access_scope` call site recorded none, an "
            "instrument failure, not a walk that skipped them")
    acts = provs = params = 0
    drop_scope = bump = strip = extra = 0
    for rel, per_file in sorted(_G1_COVERAGE_ROWS.items()):
        for comp, body, walk in per_file:
            if any(lb == "activation" for lb, _n, _p in body):
                acts += 1
            if any(lb != "activation" for lb, _n, _p in body):
                provs += 1
            if any(p for _lb, _n, ps in body for p in ps):
                params += 1
            if not walk:
                continue
            short = dict(_g1_shortenings(walk))
            if _g1_covers(body, short["drop"]) != _g1_covers(body, walk):
                drop_scope += 1
            if _g1_covers(body, short["bump"]) != _g1_covers(body, walk):
                bump += 1
            if _g1_covers(body, short["strip"]) != _g1_covers(body, walk):
                strip += 1
            if _g1_covers(body, short["extra"]) != _g1_covers(body, walk):
                extra += 1
    if not acts:
        findings.append(
            "g1 coverage: no component in the corpus has a non-empty "
            "activation scope, so the row never decides an activation walk")
    if not provs:
        findings.append(
            "g1 coverage: no component in the corpus has a provide scope, so "
            "the row never decides a receiver body")
    if not params:
        findings.append(
            "g1 coverage: no provide scope in the corpus declares a "
            "parameter, so the row never decides the per-scope parameter "
            "observation")
    if not drop_scope:
        findings.append(
            "g1 coverage: dropping a scope from every recorded walk changes "
            "no verdict, the row does not read the scope list")
    if not bump:
        findings.append(
            "g1 coverage: bumping a visited-statement count changes no "
            "verdict, the row does not read the count")
    if not strip:
        findings.append(
            "g1 coverage: stripping a parameter changes no verdict, the row "
            "does not read the parameters")
    if not extra:
        findings.append(
            "g1 coverage: adding a scope the body does not have changes no "
            "verdict, the row does not read the label list")
    if formal_text is not None:
        findings.extend(_g1_lean_findings(formal_text))
    if not findings:
        print(f"g1 coverage: {len(_G1_COVERAGE_ROWS)} files over "
              f"{_G1_COVERAGE_CENSUS['components']} components "
              f"({acts} with an activation scope, {provs} with a provide "
              f"scope, {params} declaring a parameter), observation "
              f"active={_G1_COVERAGE_CENSUS['active']} "
              f"refused={_G1_COVERAGE_CENSUS.get('refused', 0)} "
              f"no-walk={_G1_COVERAGE_CENSUS.get('no_walk', 0)}, each verdict "
              "flipping under dropping a scope, bumping a count, stripping a "
              "parameter and adding a scope, coverage of the checker's "
              "lowering walk ON THE CORPUS")
    return findings


# ------------------------------------ binding uniqueness (issue #1812)
#
# The checker's G6 `binding` refusal (`Env.bind_local` in the activation body,
# `_check_rebind` in a provide method): a binding whose name is already in
# view. The model states the rule over a scope's steps
# (`RevL.G6Binding.ScopeOK`); the exporter carries them, one `BE` row each:
#
#   BE <file> <comp> <scope> <ord> seed  <name>  a name in view at the start
#   BE <file> <comp> <scope> <ord> bind  <name>  a binding
#   BE <file> <comp> <scope> <ord> enter -       a block opens
#   BE <file> <comp> <scope> <ord> leave -       the innermost block closes
#
# `@act` is the activation body, seeded with the `requires` locals. A provide
# method `<key>.<method>` is seeded with the activation bindings made before
# its `provide` block and with its own parameters; a `requires` local is not
# in view there (`_check_rebind` consults params, method locals and
# `env.locals`). Blocks are the method's `if` arms and `while`/`for` bodies
# (`_lower_scoped_block`), a `for` binder living in its loop's block, and in
# the activation body an effect's `setup { ... }` block and a stream
# iteration's body.

ACT_SCOPE = "@act"


def _act_binding_events(stmt, out: list) -> None:
    """The `BE` events one activation-body statement contributes."""
    setup = getattr(stmt, "setup", None)
    if isinstance(stmt, (LetEffect, EffectStmt)) and setup:
        out.append(("enter", "-"))
        for inner in setup:
            if type(inner).__name__ == "LetStmt":
                out.append(("bind", inner.name))
        out.append(("leave", "-"))
    if isinstance(stmt, (LetEffect, LetApprovalStmt)) \
            and isinstance(getattr(stmt, "bind", None), str):
        out.append(("bind", stmt.bind))
    elif isinstance(stmt, StreamIterStmt):
        out.append(("enter", "-"))
        out.append(("bind", stmt.bind))
        for inner in stmt.body or ():
            _act_binding_events(inner, out)
        out.append(("leave", "-"))


def _method_binding_events(stmts, out: list) -> None:
    """The `BE` events a provide-method body contributes, in source order."""
    for ms in stmts or ():
        kind = type(ms).__name__
        if kind == "LetStmt":
            out.append(("bind", ms.name))
        elif isinstance(ms, LetEffect) and isinstance(ms.bind, str):
            out.append(("bind", ms.bind))
        elif kind == "IfStmt":
            out.append(("enter", "-"))
            _method_binding_events(ms.then, out)
            out.append(("leave", "-"))
            if ms.otherwise is not None:
                out.append(("enter", "-"))
                _method_binding_events(ms.otherwise, out)
                out.append(("leave", "-"))
        elif kind == "WhileStmt":
            out.append(("enter", "-"))
            _method_binding_events(ms.body, out)
            out.append(("leave", "-"))
        elif kind == "ForStmt":
            out.append(("enter", "-"))
            out.append(("bind", ms.bind))
            _method_binding_events(ms.body, out)
            out.append(("leave", "-"))


def binding_rows(rel: str, comp) -> list[str]:
    """The `BE` rows of one component: its activation body, then each
    provide method."""
    rows: list[str] = []

    def emit(scope: str, seed: list, events: list) -> None:
        steps = [("seed", n) for n in seed] + events
        for ord_, (kind, name) in enumerate(steps):
            rows.append("\t".join(["BE", rel, comp.name, scope, str(ord_),
                                   kind, name]))

    act: list = []
    bound: list[str] = []   # the activation's top-level bindings so far
    methods: list = []
    for stmt in comp.body:
        if isinstance(stmt, ProvideStmt):
            for pm in stmt.methods:
                events: list = []
                _method_binding_events(pm.body, events)
                methods.append((f"{stmt.key}.{pm.name}",
                                list(bound) + list(pm.params), events))
            continue
        mine: list = []
        _act_binding_events(stmt, mine)
        depth = 0
        for kind, name in mine:
            depth += {"enter": 1, "leave": -1}.get(kind, 0)
            if kind == "bind" and depth == 0:
                bound.append(name)
        act.extend(mine)
    emit(ACT_SCOPE, [local for local, _svc, _line in comp.requires], act)
    for scope, seed, events in methods:
        emit(scope, seed, events)
    return rows


def binding_verdict(seed: list[str], events: list[tuple[str, str]]) -> bool:
    """The reference's binding rule over one scope, recomputed from the `BE`
    rows: every bind's name is in no open frame, and a block's bindings are
    dropped when it closes. The outermost frame is never dropped."""
    frames: list[set[str]] = [set(seed)]
    for kind, name in events:
        if kind == "bind":
            if any(name in f for f in frames):
                return False
            frames[-1].add(name)
        elif kind == "enter":
            frames.append(set())
        elif kind == "leave" and len(frames) > 1:
            frames.pop()
    return True


def collect_spawns(node, handles: dict, rows: list) -> None:
    """Fill `handles` (var -> spawned component) and `rows` (`(bind, comp)`
    spawn payloads) from spawn acquisitions."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if type(node).__name__ in ("LetEffect", "EffectStmt"):
        acq = getattr(node, "acquire", None)
        if isinstance(acq, SpawnExpr):
            bind = getattr(node, "bind", None)
            if bind is not None:
                handles[bind] = acq.component
                rows.append((bind, acq.component))
        for f in dataclasses.fields(node):
            collect_spawns(getattr(node, f.name), handles, rows)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            collect_spawns(getattr(node, f.name), handles, rows)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            collect_spawns(x, handles, rows)


def walk_calls(node: object, out: list[tuple[str, str, str]], ctx: str) -> None:
    """Collect (receiver-root, method, marker-context) call facts.

    ctx is 'emit' for the HEAD call an emit marks, 'emitarg' for a call
    evaluated inside that head's argument list (judged as a plain position:
    one marker covers one crossing, issue #1175), 'emitnested' for the head
    of an `emit` EXPRESSION written inside that argument list (refused
    outright: the marker admits one crossing), 'plain' everywhere else — including
    under `effect ... undo ...`: the g4_unmarked_emission fixture shows the
    checker refuses an emission call whose pairing is an inverse, because a
    boundary crossing cannot be reverted by pairing. Only `emit` legalizes
    an emission, and (two-sided) `emit` around a non-emission method is
    itself a refusal ('emission not declared'). A bracket's `undo` slot is
    recorded as 'undo': judged as 'plain' for a service crossing, and given no
    host-emission row, because the checker lowers it in teardown mode."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, (EmitStmt, EmitExpr)):
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            # The marker JUDGES the head call (`_lower_emit_step` asks
            # `_is_emission_call` of the lowered expression's own node) and
            # covers that call alone (issue #1175): the head's arguments
            # lower in the mode the `emit` sits in (`lower._emit_head_args`),
            # so a call evaluated to build an argument is judged as a plain
            # position is. An unmarked `b.fetch()` emission inside
            # `emit a.send(...)` is refused for its missing marker, and
            # `ranking.strategy()` inside NotesConsole's `emit
            # webui.add_entry(...)` compiles because `Ranker` declares it
            # plain (#1169 F2 handed `emit` to the whole subtree and refused
            # it). `emitarg` names that position in the U row so the fact
            # stays readable; the rule judges it exactly as `plain`.
            # A marker written inside another marker's argument list is the
            # shape `lower._refuse_nested_emit` refuses before it judges the
            # inner call: its head is recorded as `emitnested`, a violation
            # whatever the method declares.
            head_ctx = "emitnested" if ctx == "emitarg" else "emit"
            expr = getattr(node, "expr", None)
            if isinstance(expr, ExprCall):
                route = _route_values(expr.callee)
                if route is not None:
                    out.append((*route, head_ctx))
                for a in expr.args:
                    walk_calls(a, out, "emitarg")
            else:
                walk_calls(expr, out, "emit")
            for f in dataclasses.fields(node):
                if f.name != "expr":
                    walk_calls(getattr(node, f.name), out, "emit")
        return
    if isinstance(node, ExprCall):
        route = _route_values(node.callee)
        if route is not None:
            out.append((*route, ctx))
        for a in node.args:
            walk_calls(a, out, ctx)
        return
    if isinstance(node, (EffectStmt, LetEffect)):
        # A bracket's `undo` is a teardown slot. The checker lowers it in
        # "undo" mode, where the marker rule does not apply (an emission there
        # is G5's to refuse), so its calls are recorded as `undo`: judged as
        # `plain` for a service crossing, as before, and given no host row.
        for f in dataclasses.fields(node):
            walk_calls(getattr(node, f.name), out,
                       "undo" if f.name == "undo" else ctx)
        return
    if isinstance(node, ExprArrow) and ctx == "emitarg":
        # An arrow's body runs when the arrow is CALLED, not while the
        # enclosing emit's arguments are evaluated: it leaves the argument
        # list (`lower.py` clears `_in_emit_args` for the body), so a marked
        # crossing written inline there is the same crossing it is when the
        # arrow is bound by `let` and passed by name.
        walk_calls(node.body, out, "plain")
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            walk_calls(getattr(node, f.name), out, ctx)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            walk_calls(x, out, ctx)


def _spawn_templates(prog) -> set[str]:
    """Every component named by a `spawn` anywhere in the program — the
    linker's `templates` set (`lower._link`). A spawn target is a RUNTIME
    instance, not a static composition member: it is excluded from the
    G2/G3 table and from `loadOrder`, because each instance is created in
    its own fresh local realm. Without this the model would see two
    per-tenant worker templates as one G2 provision conflict, which is not
    what revl decides."""
    found: set[str] = set()

    def walk(node: object) -> None:
        if isinstance(node, SpawnExpr):
            found.add(node.component)
        if dataclasses.is_dataclass(node) and not isinstance(node, type):
            for f in dataclasses.fields(node):
                walk(getattr(node, f.name))
            return
        if isinstance(node, (list, tuple)):
            for x in node:
                walk(x)

    for c in prog.components:
        walk(c.body)
    for fn in prog.fn_decls:
        walk(fn.body)
    return found


def _isolate_map(comp) -> dict[str, str]:
    """The component's `isolate <key> in realm(<r>)` clauses — `lower._realm`'s
    table. A key with no clause stays in the shared realm, which is
    `RevL.Manifest.sharedRealm` (the empty string) on the model's side.

    `isolate <key> in realms(...)` (the multi-realm ROUTE, item 162) is a
    different construct and is NOT folded in here: a routed key resolves
    per-realm at each leg rather than pinning one realm, which the model's
    one-realm-per-key `LComponent.realm` cannot express. Its legs are not
    modeled: the routed REQUIREMENT is elided from the V row's manifest on
    both sides (`Oracle.toLComponent`, `reference_from_tsv`) rather than
    mis-spelled into the shared realm, where it would read as the
    component's own provision (a phantom G3 self-provision), and the route
    is carried only as the A9 installation fact (`PR`).
    `tests/formal_corpus/a9_routes_installs_key.rvl` is the corpus file that
    uses one."""
    out: dict[str, str] = {}
    for stmt in comp.body:
        if isinstance(stmt, IsolateStmt):
            out[stmt.key] = stmt.realm
    return out


# --------------------------------------------------------- host acquisition
#
# A HOST acquire verb (`Pool.open`, `Map.new`, `Stream.source`) opens a host
# resource whose release is a SEPARATE verb, so it is legal ONLY as the
# acquisition of an `effect <acquire> undo <release>` bracket — the one
# construct that registers the release with the activation's teardown
# accumulator (`typecheck._HOST_ACQUIRE_VERBS`,
# `lower._refuse_unbracketed_host_acquire`). Anywhere else — a plain `let`, an
# `emit` expression, a teardown slot, or a `fn` body a component reaches — the
# resource is acquired irreversibly (G4, category `acquire`).
#
# This is the SAME G4 guarantee the marker rule serves, over a different fact:
# not "is this crossing marked" but "does this host acquisition sit where its
# release is registered". The exporter carries the fact and its POSITION; the
# model owns the verb table and states the rule (`Oracle.hostAcquireOK`),
# exactly as the exporter carries a call's `emit` context and the model owns
# the marker rule (issue 334).


def _host_dotted(callee: object) -> str | None:
    """The dotted verb of a `Type.method(..)` call — a host-object family
    surface — or None. Only a CAPITALISED root is a host family constructor
    (`Pool.open`, `Map.new`); a lower-cased receiver (`pool.close`) is a
    method on a bound local, never a host acquisition."""
    rt = _route(callee)
    if rt and rt[1] and rt[0][:1].isupper():
        return f"{rt[0]}.{rt[1]}"
    return None


def _host_calls(node, pos: str, out: list[tuple[str, str]]) -> None:
    """Collect (verb, position) for every host-family call in `node`.

    Position is `bracket` when the verb is the ROOT of an `effect`'s
    acquisition expression (the only legal site), and otherwise the site the
    checker names: `undo` for a teardown slot, `emit` for an emit expression,
    `plain` for everything else. Identity, not shape: only the bracket's own
    root call is `bracket`, so `effect wrap(Pool.open(..)) undo ..` — a pool
    the inverse never names — is `plain`, refused exactly as the checker
    refuses it."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, (EmitStmt, EmitExpr)):
        for f in dataclasses.fields(node):
            _host_calls(getattr(node, f.name), "emit", out)
        return
    if type(node).__name__ in ("EffectStmt", "LetEffect"):
        acq = getattr(node, "acquire", None)
        undo = getattr(node, "undo", None)
        if isinstance(acq, ExprCall):
            verb = _host_dotted(acq.callee)
            if verb is not None:
                out.append((verb, "bracket"))
            for a in acq.args:
                _host_calls(a, "plain", out)
        else:
            _host_calls(acq, "plain", out)
        _host_calls(undo, "undo", out)
        return
    if isinstance(node, ExprCall):
        verb = _host_dotted(node.callee)
        if verb is not None:
            out.append((verb, pos))
        for a in node.args:
            _host_calls(a, pos, out)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _host_calls(getattr(node, f.name), pos, out)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _host_calls(x, pos, out)


def _host_calls_flat(node, out: list[tuple[str, str]]) -> None:
    """Every host-family call in `node` as position `fn`, IGNORING effect
    structure: a reached `fn` body is refused for any host acquisition
    regardless of a bracket, because it has no teardown accumulator to hold
    the release (`lower._scan`)."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, ExprCall):
        verb = _host_dotted(node.callee)
        if verb is not None:
            out.append((verb, "fn"))
        for a in node.args:
            _host_calls_flat(a, out)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _host_calls_flat(getattr(node, f.name), out)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _host_calls_flat(x, out)


def _named_call_roots(node, out: set[str]) -> None:
    """The receiver roots of every call in `node` — the fn-call graph seed."""
    if node is None or isinstance(node, (str, int, float, bool)):
        return
    if isinstance(node, ExprCall):
        rt = _route(node.callee)
        if rt:
            out.add(rt[0])
        for a in node.args:
            _named_call_roots(a, out)
        return
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            _named_call_roots(getattr(node, f.name), out)
        return
    if isinstance(node, (list, tuple)):
        for x in node:
            _named_call_roots(x, out)


def _reached_fns(comp, fns: dict) -> set[str]:
    """The named functions a component body reaches, transitively — the
    checker's `_scan` reach (`lower.py`). A host acquisition in one of these
    is refused because residue is defined against the ACTIVATION whose
    teardown the helper contributes nothing to; a `pub fn` no component reaches
    is a library entry point revl promises nothing about, and is not here."""
    frontier: set[str] = set()
    for stmt in comp.body:
        _named_call_roots(stmt, frontier)
    frontier &= set(fns)
    reached: set[str] = set()
    while frontier:
        name = frontier.pop()
        if name in reached:
            continue
        reached.add(name)
        callees: set[str] = set()
        _named_call_roots(fns[name].body, callees)
        frontier |= (callees & set(fns)) - reached
    return reached


def _host_acquire_facts(comp, fns: dict) -> list[tuple[str, str]]:
    """Every host-family acquisition a component's reachable code names, with
    its position. The component's own statements keep their structural
    position (a bracket root is legal); a reached `fn` body has no teardown
    accumulator at all, so every host acquisition in one is `fn` — illegal
    wherever it sits, matching the checker's blanket refusal in a reached fn."""
    out: list[tuple[str, str]] = []
    for stmt in comp.body:
        _host_calls(stmt, "plain", out)
    for name in sorted(_reached_fns(comp, fns)):
        for stmt in fns[name].body:
            _host_calls_flat(stmt, out)
    return out



# ---------------------------------------------------------------- config-data
#
# The THIRD rule under the G4 guarantee, and the first that is not about a
# crossing at all. `g4OK` (the marker rule) and `hostAcquireOK` (the acquire
# rule) both judge something a body DOES; config-is-data (item 378,
# `typecheck.check_config_field_is_data`) judges a config field's declared
# TYPE — a config value is injected as static data at plug/spawn/load time, so
# its type must be built, transitively, out of data. An arrow field is a live
# callable invoked past every authority fold; a `service` field is a capability
# handed over with no wiring at all.
#
# The model had no type-shape facts, so a refusal of this class was invisible
# to it and reported as `missed-G4` — fatal — wherever a fixture for it was
# placed (issue 1161). The export now decomposes a config field's declared type
# the way `Z`/`Y` decompose a capability: the SHIPPED tables and the shipped
# splitter classify each node the type reaches, and the JUDGMENT — that every
# reached node is a data form — is stated on both verdict sides.
#
# The classification is an ALLOWLIST on both sides, matching the checker's own
# discipline (`_walk_config_type` refuses a head that is not *provably* data
# rather than denying two known-bad ones). A form neither side has heard of is
# therefore refused, which is the SAFE direction: the model can only become
# stricter than the checker, never blind to one of its refusals.
CONFIG_DATA_FORMS = frozenset(
    {"scalar", "container", "record", "variant", "struct", "tparam"})


def config_type_defs(prog) -> dict[str, dict]:
    """The lightweight type table `check_config_field_is_data` resolves nominal
    heads through — `lower._check_config`'s own construction, clause for
    clause, so a record/ADT/alias resolves here exactly as it does there."""
    out: dict[str, dict] = {}
    for decl in prog.type_decls:
        if decl.fields:
            out.setdefault(
                decl.name,
                {"kind": "record", "params": list(decl.params or ()),
                 "fields": {f.name: f.type for f in decl.fields}})
        else:
            out.setdefault(
                decl.name,
                {"kind": "variant", "params": list(decl.params or ()),
                 "cases": [{"name": c.name, "payload": c.payload}
                           for c in decl.cases]})
    return out


def config_shape(type_name: str | None, *, service_names: set[str],
                 type_defs: dict, visited: frozenset = frozenset(),
                 tparams: frozenset = frozenset(),
                 out: "list[tuple[str, str]] | None" = None
                 ) -> list[tuple[str, str]]:
    """Every node `type_name` reaches, as `(form, spelling)` in walk order.

    A transcription of `typecheck._walk_config_type` with one difference: the
    checker RAISES at the first offender, and this walk records it and carries
    on with its siblings. The two are equivalent for the verdict — "some node
    is not a data form" is exactly "the checker's descent raises somewhere" —
    and recording all of them makes the fact set independent of the order the
    descent happens to take.

    An offender is never descended into, which the checker does not do either
    (it has already raised), so the walk terminates on the same `visited`
    guard the checker uses for a recursive type."""
    if out is None:
        out = []
    # `taint.extract_and_normalize` runs before the checker and STRIPS every
    # `Secret[T]`/`Untrusted[T]`/`Trusted[T]`/`Retained[T, p]` qualifier off a
    # declared type in place, so `check_config_field_is_data` is handed the
    # bare type and `config { api_key: Secret[Str] }` is a `Str` field by the
    # time it is judged. This export parses the corpus and does NOT run the
    # taint pass, so it applies that ONE normalization with the shipped
    # function — idempotent, and byte-identical on a type carrying no
    # qualifier. Without it, every `Secret[T]` config field in the tree would
    # read as an opaque head and the model would refuse three files revl
    # accepts.
    type_name = strip_qualifiers(type_name)
    if not type_name:
        return out
    type_name = type_name.strip()

    def walk(target, *, visited=visited, tparams=tparams):
        config_shape(target, service_names=service_names, type_defs=type_defs,
                     visited=visited, tparams=tparams, out=out)

    sfields = structural_fields(type_name)
    if sfields is not None:
        out.append(("struct", type_name))
        for ftype in sfields.values():
            walk(ftype)
        return out
    head, args = parse_type(type_name)
    if head == FN_HEAD:
        out.append(("arrow", type_name))
        return out
    if head in service_names:
        out.append(("service", type_name))
        return out
    if head in tparams:
        out.append(("tparam", type_name))
        return out
    if head in _CONFIG_DATA_CONTAINERS:
        out.append(("container", type_name))
        for arg in args:
            walk(arg)
        return out
    if head in _CONFIG_DATA_SCALARS:
        out.append(("scalar", type_name))
        for arg in args:
            walk(arg)
        return out
    info = type_defs.get(head or "")
    if info is None:
        # Nothing here proves the field is data. The checker splits the
        # diagnostic between an erased head (`Any`/`Value`/`Never`, each a
        # `compatible` wildcard in some direction) and any other unresolvable
        # one; both refuse, and the two forms are kept apart so the fact says
        # WHICH shape reopened the hole.
        out.append(("erased" if head in _CONFIG_ERASED else "opaque",
                    type_name))
        return out
    out.append((info.get("kind") or "variant", type_name))
    if head not in visited:
        child_visited = visited | {head}
        child_tparams = frozenset(info.get("params") or ())
        if info.get("kind") == "record":
            for ftype in (info.get("fields") or {}).values():
                walk(ftype, visited=child_visited, tparams=child_tparams)
        else:
            for case in info.get("cases") or []:
                payload = case.get("payload")
                if payload is not None:
                    walk(payload, visited=child_visited, tparams=child_tparams)
                    continue
                name = case.get("name")
                if _is_type_expression(name, type_defs, child_tparams):
                    walk(name, visited=child_visited, tparams=child_tparams)
    # A user generic head carries data in its type arguments too; walked with
    # the OUTER type-parameter scope, since they are written at this use site.
    for arg in args:
        walk(arg)
    return out


#: The positions a reach of a `deferred` emission extern can sit in (`DR`
#: rows, issue #1742), and the scopes. Read off the same AST walk the checker
#: makes (`lower._refuse_teardown_externs_in_fn_bodies`): a CALL is the extern
#: in a call's callee position, `arrow` when that call sits inside an arrow,
#: and a VALUE is any other reference to it. The rule over them is stated in
#: the model (`RevL.G4Deferred`), not here.
DEFERRED_SCOPES = ("fn", "test", "component")
DEFERRED_POSITIONS = ("call", "arrow", "value")


def _deferred_reaches(node, deferred: set, out: list, in_arrow: bool = False) -> None:
    """Every reach of a `deferred` extern under `node`, as (extern, position)."""
    if isinstance(node, ExprArrow):
        in_arrow = True
    if isinstance(node, ExprVar) and node.name in deferred:
        out.append((node.name, "value"))
    if isinstance(node, ExprCall) and isinstance(node.callee, ExprVar) \
            and node.callee.name in deferred:
        out.append((node.callee.name, "arrow" if in_arrow else "call"))
    if dataclasses.is_dataclass(node) and not isinstance(node, type):
        for f in dataclasses.fields(node):
            child = getattr(node, f.name)
            if f.name == "callee" and isinstance(node, ExprCall) \
                    and isinstance(child, ExprVar):
                continue  # the callee position is the CALL, recorded above
            _deferred_reaches(child, deferred, out, in_arrow)
    elif isinstance(node, (list, tuple)):
        for x in node:
            _deferred_reaches(x, deferred, out, in_arrow)


def deferred_reach_rows(prog, rel: str) -> list[str]:
    """`DR <file> <scope> <owner> <extern> <position>`: one row per reach of a
    `deferred` emission extern, in the body of a `fn`, a `test` or a
    component (issue #1742). Facts only: which reaches are legal is the
    model's `RevL.G4Deferred.legalB`."""
    deferred = {e.name for e in prog.externs if getattr(e, "deferred", False)}
    if not deferred:
        return []
    rows: list[str] = []
    scopes = ([("fn", fn.name, fn.body) for fn in prog.fn_decls]
              + [("test", t.name, t.body) for t in prog.tests]
              + [("component", c.name, c.body) for c in prog.components])
    for scope, owner, body in scopes:
        found: list = []
        _deferred_reaches(body, deferred, found)
        for ext, pos in found:
            rows.append("\t".join(["DR", rel, scope, owner, ext, pos]))
    return rows


#: The scopes and positions of an emission value reach (`EVR` rows, issues
#: #2842 and #2834). A test body is not read by the checker's rule, so it
#: exports no row. The positions are the `DR` walk's.
EMISSION_VALUE_SCOPES = ("fn", "component")
EMISSION_VALUE_POSITIONS = DEFERRED_POSITIONS


def _emission_value_names(prog) -> set:
    """The names an emission value reach is keyed by: every `extern emission`
    and every `fn` whose body reaches one, by a call or as a value, to a
    fixed point. Read off the AST, independently of the checker's own
    closure (`emission_analysis._emission_value_externs`)."""
    names = {e.name for e in prog.externs
             if getattr(e, "classification", None) == "emission"}
    bodies = {fn.name: fn.body for fn in prog.fn_decls}
    changed = True
    while changed:
        changed = False
        for name, body in bodies.items():
            if name in names:
                continue
            found: list = []
            _deferred_reaches(body, names, found)
            if found:
                names.add(name)
                changed = True
    return names


def emission_value_rows(prog, rel: str) -> list[str]:
    """`EVR <file> <scope> <owner> <name> <position>`: one row per reach of a
    name in `_emission_value_names`, in the body of a `fn` or a component.
    Facts only: which reaches are legal is the model's
    `RevL.G4EmissionValue.legalB`."""
    names = _emission_value_names(prog)
    if not names:
        return []
    rows: list[str] = []
    scopes = ([("fn", fn.name, fn.body) for fn in prog.fn_decls]
              + [("component", c.name, c.body) for c in prog.components])
    for scope, owner, body in scopes:
        found: list = []
        _deferred_reaches(body, names, found)
        for name, pos in found:
            rows.append("\t".join(["EVR", rel, scope, owner, name, pos]))
    return rows


def config_rows(prog, rel: str) -> list[str]:
    """`CF` (a config field is declared) + `CN` (one node its type reaches)
    for every config field in the file — a component's and an extern's, the
    two `lower._check_config` is called for."""
    svc_names = {svc.name for svc in prog.services}
    tdefs = config_type_defs(prog)
    owners = [("component", c.name, c.config) for c in prog.components]
    owners += [("extern", e.name, e.config or ()) for e in prog.externs]
    rows: list[str] = []
    for kind, owner, fields in owners:
        for cfg in fields:
            rows.append("\t".join(
                ["CF", rel, kind, owner, cfg.name, cfg.type or "-"]))
            nodes = config_shape(cfg.type, service_names=svc_names,
                                 type_defs=tdefs)
            for i, (form, spelling) in enumerate(nodes):
                rows.append("\t".join(
                    ["CN", rel, kind, owner, cfg.name, str(i), form,
                     spelling]))
    return rows


def _a2_step(stmt: object) -> str:
    """One activation-body statement as the A2 rule sees it (issue 1166):
    the four statement forms `lower._dispatch_action` refuses once
    `provide_seen_line` is set are `acquire`; a `provide` block is what sets
    it; everything else moves nothing. A component `if` arm admits only
    `fail` and nested `if` (`_lower_component_guard_stmts`), so the body is
    flat for this rule and no acquisition can hide inside an arm."""
    if isinstance(stmt, (LetEffect, EffectStmt, TimerStmt, StreamIterStmt)):
        return "acquire"
    if isinstance(stmt, ProvideStmt):
        return "provide"
    return "other"



#: Files the checker ACCEPTED whose lowered document produced no `JR` row, and
#: the components of used modules each lowered document carried that are not
#: the file's own. Both are reset by `export` and read by `ir_coverage`.
_IR_UNLOWERED: list[str] = []
_IR_FOREIGN: dict[str, int] = {}


def _declared_in(source: object, rel: str) -> bool:
    """Whether a lowered component's `source` is the file `rel`. The IR names
    the declaring file relative to the invocation (issue #2072), so both sides
    are resolved against the working directory the way the checker's own
    output is."""
    if not isinstance(source, str) or not source:
        return False
    return (os.path.realpath(os.path.abspath(source))
            == os.path.realpath(str(REPO / rel)))


def ir_fact_rows(rel: str, lowered: dict) -> tuple[list[str], int]:
    """The `JR` facts: one row per component of a LOWERED IR document (issue
    #2739), carrying `provides`, the sparse `isolate` map and a role. These
    are the fields the backends consume and the model's V row never read,
    because it reads the parsed AST. A lowering that drops or moves a realm
    therefore shows up as a slot mismatch in the oracle instead of only in a
    backend at run time.

    The role is the DOCUMENT's own: a component is a `template` exactly when
    the lowered `manifest.templates` names it, which is the list `lower._link`
    uses to keep a spawn target out of the static composition. Lowering still
    lists the template in `components`, because the backends instantiate it,
    so it is the role column and not the row that carries the exclusion.

    The rows are the file's own components, selected by each entry's
    `source`. A component declared by a `use`d module is another file's
    composition, as the model's V row treats it, and is returned as the second
    value so the census can say how many the rows do not cover. `-` is the
    export's empty column (the same spelling the `EX` rows use), so `parseJR`
    can tell `no keys` from a key named the empty string."""
    templates = set((lowered.get("manifest") or {}).get("templates") or ())
    rows: list[str] = []
    foreign = 0
    for entry in lowered.get("components") or ():
        name = entry.get("name")
        if name is None:
            continue
        if not _declared_in(entry.get("source"), rel):
            foreign += 1
            continue
        provides = ",".join((entry.get("provides") or {}).keys()) or "-"
        isolate = ",".join(
            f"{k}={v}" for k, v in
            sorted((entry.get("isolate") or {}).items())) or "-"
        role = "template" if name in templates else "member"
        rows.append("\t".join(["JR", rel, name, provides, isolate, role]))
    return rows, foreign


def _resolve_use_file(path: Path, use_path: str) -> Path | None:
    """The file a `use` path names, resolved in the compiler's own order
    (`revl.compiler._Loader.resolve_use`): relative to the importing file
    first, then each `REVL_IMPORT_PATH` entry, then the revl stdlib's parent
    (so a bare `use \"stdlib/wire.rvl\"` reaches the repo's stdlib)."""
    candidates = [path.parent / use_path]
    for entry in os.environ.get("REVL_IMPORT_PATH", "").split(os.pathsep):
        if entry.strip():
            candidates.append(Path(entry.strip()) / use_path)
    candidates.append(stdlib_root().parent / use_path)
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _used_module_services(path: Path, prog) -> dict:
    """The services a file's NAMED `use` imports bring into its service table
    (issue #3640). `compile_files` merges exactly these into the composition
    service table — a service is referred to by its interface name, not a
    module-qualified path, so an alias (`use \"m.rvl\" as m`) imports none —
    and this exporter must see the same table or a crossing into a used
    module's service (`emit wire.take(...)` under `requires wire: Wire` with
    `use \"stdlib/wire.rvl\" { Wire }`) gets no (cap, bound) pair and no F row.
    A name the file itself declares wins, as the merged program's own
    declaration does."""
    out: dict = {}
    for use in prog.uses:
        if use.names is None:
            continue
        used_path = _resolve_use_file(path, use.path)
        if used_path is None:
            continue
        try:
            used = Parser(used_path.read_text(encoding="utf-8"),
                          str(used_path)).parse()
        except RevlError:
            continue
        for name in use.names:
            svc = next((s for s in used.services if s.name == name), None)
            if svc is not None and svc.name not in out:
                out[svc.name] = svc
    return out


def export() -> tuple[list[str], dict[str, dict], dict[str, object]]:
    """Parse the corpus; return (tsv rows, per-file facts, census)."""
    _IR_UNLOWERED.clear()
    _IR_FOREIGN.clear()
    tsv: list[str] = []
    file_facts: dict[str, dict] = {}
    caps_seen: set[str] = set()
    refusals: dict[str, str] = {}
    componentless: list[str] = []
    files = comps = stmts = 0
    for path in corpus_files():
        files += 1
        rel = str(path.relative_to(REPO))
        try:
            prog = Parser(path.read_text(encoding="utf-8"), str(path)).parse()
        except RevlError as e:
            # A parse-time REFUSAL is a VERDICT, not a skip (item 418 step 7):
            # revl rejecting the file IS the answer, and dropping it hid
            # `g4_missing_undo.rvl` (literally the shape G4 forbids) and both
            # G6 fixtures from every count in this harness.
            refusals[rel] = classify(e).get("code") or "UNCODED"
            tsv.append("\t".join(["X", rel, refusals[rel]]))
            # The A5 half the export cannot carry: a document that violates
            # the rule is refused AT PARSE, so it contributes no facts. Read
            # off the refusal's own sentence and code (issue #2114).
            tsv.extend(a5_refusal_rows(rel, e))
            continue
        if not prog.components:
            # Parsed, but there is no composition to model. Recorded by name
            # (item 418 step 7) rather than dropped: the file still reaches
            # the checker-alignment report, where its refusal code — G1 for
            # `g1_template_undeclared.rvl`, and five `g4_extern_*` fixtures —
            # is named as OUTSIDE the model's fragment instead of vanishing.
            componentless.append(rel)
            tsv.append("\t".join(["N", rel]))
            continue
        svc_objs = {svc.name: svc for svc in prog.services}
        # issue #3640: services from `use`d modules enter the table exactly as
        # compile_files merges them, so crossings into them get bounds and F
        # rows (the file's own declarations win a name clash).
        for _n, _svc in _used_module_services(path, prog).items():
            svc_objs.setdefault(_n, _svc)
        services = {n: {m: md.emission for m, md in s.methods.items()}
                    for n, s in svc_objs.items()}
        bounds = _bound_index(svc_objs)
        em_set = {k for k, (mode, _e) in bounds.items() if mode != "plain"}
        # service-method emission bound facts: B (mode) + Q (scoped entries).
        for (svc, meth), (mode, entries) in sorted(bounds.items()):
            tsv.append("\t".join(["B", rel, svc, meth, mode]))
            for e in sorted(entries):
                tsv.append("\t".join(["Q", rel, svc, meth, e]))
        emitting = _fn_emitting(prog)
        # The capability TOKENS each host callable reaches, for the F row's
        # bound column (`_reach_call`) and the approval floor's crossings.
        host_tokens = _emitting_tokens(prog)
        templates = _spawn_templates(prog)
        fns_by_name = {fn.name: fn for fn in prog.fn_decls}
        # provide-key -> service, file-wide (children resolve handle receivers).
        psvc = {c.name: {k: s for k, s, _ln in c.provides} for c in prog.components}

        # whole-Prog export (#276): the extern table (EX), the fn call graph
        # (FN, with the first-class-dispatch `star` marker), and the fuel the
        # oracle folds under (PG). File-wide, once, so the oracle rebuilds one
        # `RevL.Lemmas.Prog` per file. `fuel = len(fns)`: a shortest reach path
        # to a crossing visits each fn at most once, so that many unrollings
        # reach the fixed point (D8). Parsed but UNUSED until the oracle's
        # deciders read them (the #268 land-the-export-first discipline).
        ex_norm: dict[str, tuple[str, list[str]]] = {
            e.name: (e.classification, list(e.capabilities or ()))
            for e in prog.externs}
        fn_calls: dict[str, list[str]] = {}
        fn_values: dict[str, set[str]] = {}
        for fn in prog.fn_decls:
            fn_calls[fn.name], fn_values[fn.name] = _fn_body_calls(fn.body)
        _rc, reach_crosses, _rn = _prog_reach(ex_norm, fn_calls)
        crossing_names = {n for n, x in reach_crosses.items() if x}
        star_fns = {name: bool(vals & crossing_names)
                    for name, vals in fn_values.items()}
        tsv.append("\t".join(["PG", rel, str(len(prog.fn_decls))]))
        extern_class_of = {e.name: e.classification for e in prog.externs}
        file_root_kinds = _file_root_kinds(prog)
        # model roles and councils (issue #1811), file-wide
        model_roles, model_councils = _model_tables(prog, str(path))
        file_has_mp = False
        tsv.extend(model_role_reach_rows(rel, model_roles, caps_seen))
        tsv.extend(council_rows(rel, prog))
        tsv.extend(g9_rows(rel))
        tsv.extend(g9coverage_rows(rel, prog))
        tsv.extend(g1coverage_rows(rel, prog))
        tsv.extend(retain_rows(rel))
        tsv.extend(g4inverse_rows(rel, prog))
        tsv.extend(a5_rows(rel, prog))
        # async names (AN, issue #1808), file-wide
        for name in async_names(prog):
            tsv.append("\t".join(["AN", rel, name]))
        # The service operations a bracket inverse READS as a value
        # (`undo dispatch1(w.task.run)`, issue #1792), each declared in the
        # `Prog` below as an `emission` boundary named `<Service>.<op>`. No
        # extern can be spelled with a dot, so the names cannot collide.
        op_boundaries: dict[str, list[str]] = {}
        for e in prog.externs:
            tsv.append("\t".join([
                "EX", rel, e.name, e.classification,
                _undo_callee(e.undo) or "-", _undo_callee(e.compensate) or "-",
                ",".join(e.capabilities or ())]))
        for fn in prog.fn_decls:
            tsv.append("\t".join([
                "FN", rel, fn.name, ",".join(fn_calls[fn.name]),
                "star" if star_fns.get(fn.name) else "plain"]))

        # config-is-data facts (CF/CN), file-wide: the declared config fields
        # and, decomposed by the shipped tables, the type nodes each one
        # reaches. An extern's config is judged at the same bar as a
        # component's, so both owners ship rows (issue 1161).
        tsv.extend(config_rows(prog, rel))
        # deferred-position facts (DR, issue #1742), file-wide: every reach of
        # a `deferred` emission extern and where it sits.
        tsv.extend(deferred_reach_rows(prog, rel))
        # emission value facts (EVR, issues #2842 and #2834), file-wide: every
        # reach of an emission extern, or of a `fn` reaching one, and where
        # it sits.
        tsv.extend(emission_value_rows(prog, rel))

        # approval-floor facts (AR), file-wide: the approval-required tokens.
        # The per-crossing AX/AE rows follow each component below.
        approval_required = _approval_required(prog)
        for token in approval_required:
            tsv.append("\t".join(["AR", rel, token]))
        extern_caps = {e.name: list(e.capabilities or ()) or [e.name]
                       for e in prog.externs
                       if getattr(e, "classification", "") == "emission"}

        ff: dict = {"components": {}}
        for c in prog.components:
            # A routed requirement (`isolate k in realms(...)`, item 162) is
            # exported as a `PR` fact below. M stays the faithful manifest;
            # it is the V-row MODEL on both sides that elides a routed
            # requirement (`Oracle.toLComponent`, `reference_from_tsv`),
            # because the linker resolves it per leg and never through the
            # single-realm table.
            routed = [stmt.key for stmt in c.body if isinstance(stmt, RouteStmt)]
            requires = [(local, svc) for local, svc, _line in c.requires]
            provides = [key for key, _svc, _line in c.provides]
            require_map = dict(requires)
            realms = _isolate_map(c)
            comps += 1
            # M carries the REALM map and the template flag, the two facts
            # `RevL.Manifest` needs to state revl's actual G2/G3 rule: the
            # unit is the `(key, realm)` SLOT, and a spawn target is not a
            # member of the static composition at all.
            tsv.append(
                "\t".join(["M", rel, c.name,
                           ",".join(r for r, _s in requires),
                           ",".join(provides),
                           ",".join(f"{k}={v}" for k, v in sorted(realms.items())),
                           "template" if c.name in templates else "member"])
            )
            for local, svc in requires:
                tsv.append("\t".join(["R", rel, c.name, local, svc]))
            for key, svc, _ln in c.provides:
                tsv.append("\t".join(["C", rel, c.name, key, svc]))
            # PB: one row per installed provide BLOCK, in body order (issue
            # 1167). C above reads the `provides` CLAUSE; A9 is the rule that
            # the two agree, so the A9 row needs the block as its own fact —
            # read off the same AST node `lower._lower_provide` refuses on.
            # A double install is a repeated row, not a collapsed one.
            for stmt in c.body:
                if isinstance(stmt, ProvideStmt):
                    tsv.append("\t".join(["PB", rel, c.name, stmt.key]))
            # PR: one row per `isolate k in realms(...)` bind (issue #1172).
            # The converse of A9 exempts a routed key from needing a block,
            # so the exemption is exported as DATA off the `RouteStmt` the
            # checker records into `routes`, never inferred here.
            for key in routed:
                tsv.append("\t".join(["PR", rel, c.name, key]))

            # require-held capability facts (K): the boundaries a requires
            # binding hands this component — the structured valuations of the
            # service's emission declarations (the held side of attenuation).
            # K feeds the attenuation fold and nothing else, so it carries the
            # ATTENUATION spelling only: the declared token where the service
            # declares one, the namespaced SERVICE where it does not
            # (`lower._held_capabilities_pairs`, clause for clause).
            krows: list[tuple[str, str]] = []
            for local, svc in requires:
                em = [(mode, ents) for (s, _m), (mode, ents) in bounds.items()
                      if s == svc and mode != "plain"]
                if not em:
                    krows.append((local, _undeclared_cap(svc)))
                    continue
                for mode, ents in em:
                    if mode == "any":
                        krows.append((local, _undeclared_cap(svc)))
                    else:
                        for e in ents:
                            krows.append((local, _declared_cap(e)))
            for local, cap in sorted(krows):
                caps_seen.add(cap)
                tsv.append("\t".join(["K", rel, c.name, local, cap]))

            # spawn facts. S = attenuation edge, and ONLY an activation-body
            # spawn is one: a provide-method spawn is already bounded by that
            # method's `emission[...]` clause, so the activation body is the
            # hole attenuation closes (lower._activation_spawn_sites). H = a
            # spawn binding, collected EVERYWHERE, because a `w.task.run(...)`
            # receiver must resolve wherever the handle was bound.
            handles: dict[str, str] = {}
            act_spawns: list[tuple[str, str]] = []
            for stmt in c.body:
                if isinstance(stmt, ProvideStmt):
                    collect_spawns(stmt, handles, [])
                else:
                    collect_spawns(stmt, handles, act_spawns)
            for _bind, child in sorted(dict(act_spawns).items()):
                tsv.append("\t".join(["S", rel, c.name, child]))
            for bind, child in sorted(handles.items()):
                tsv.append("\t".join(["H", rel, c.name, bind, child]))
            # ... and the locals that ALIAS one of those handles' provisions
            # (`let t = w.task`). Collected everywhere `handles` is, and for
            # the same reason: the receiver must resolve wherever it was bound.
            # No TSV row: an alias is a spelling of the H binding it resolves
            # to, and the U rows it produces already carry the resolved
            # (service, method), so both sides read the same crossing.
            aliases: dict[str, tuple[str, str]] = {}
            # the method parameters first, so a receiver written in place over
            # one (`(if c { p } else { p }).charge(n)`) resolves through it
            collect_service_params(c, psvc, svc_objs, aliases)
            for stmt in c.body:
                collect_provision_aliases(stmt, handles, aliases)
            # ... and the SERVICE-TYPED arrow parameters an application binds a
            # provision into (`let f = (t: Task) => t.run(p); f(w.task, p)`),
            # one indirection past the `let` alias above (GHSA-wg4v-r47x-52p2).
            collect_arrow_param_aliases(c.body, handles, aliases, services)

            # activation emit-step surface (A): the component's OWN marked
            # crossings — the base of the attenuation reach.
            # A feeds the attenuation fold and nothing else, so — like K — it
            # carries the attenuation spelling only.
            act_reach: "set[tuple[str, str]]" = set()
            for stmt in c.body:
                walk_reach(stmt, act_reach, "emit-step", require_map, handles,
                           psvc, bounds, em_set, emitting, aliases,
                           host_tokens)
            act_caps = {cap for cap, _bound in act_reach}
            caps_seen.update(act_caps)
            for cap in sorted(act_caps):
                tsv.append("\t".join(["A", rel, c.name, cap]))
            # the component's held set, for the model-reach edges (#1811)
            held_strs: set[str] = set(act_caps) | {cap for _l, cap in krows}

            # host acquisition facts (HA): each host-family acquisition the
            # component's reachable code names, with the POSITION that decides
            # its legality. The model owns the verb table and states the rule
            # (issue 334); the exporter carries where each acquisition sits.
            for verb, position in _host_acquire_facts(c, fns_by_name):
                tsv.append("\t".join(["HA", rel, c.name, verb, position]))

            # provide-method reach (F): emission caps a method's body crosses
            # (all-call) — the bound check's left side and, with A, the
            # component surface for attenuation. It is the ONE row both
            # surfaces read, so it carries BOTH spellings: `cap` is the
            # attenuation element (the declared boundary) and `bound` is the
            # bound element (the wiring key the crossing went through). They
            # differ, and collapsing them is the laundering hole. The ninth
            # column, `via`, is the `k.m` a crossing through a required key
            # names, or `*` when the crossing names no verb of the key; the
            # bound admits a declared `k.m` only for a key every crossing of
            # which is such a verb (issue #3485). One row per (pair, via):
            # a key reached both ways carries both rows.
            for stmt in c.body:
                if isinstance(stmt, ProvideStmt):
                    svc = psvc.get(c.name, {}).get(stmt.key)
                    if svc is None:
                        continue
                    for pm in stmt.methods:
                        reach: "set[tuple[str, str]]" = set()
                        vias: "dict[tuple[str, str], set[str]]" = {}
                        for inner in pm.body:
                            walk_reach(inner, reach, "all", require_map, handles,
                                       psvc, bounds, em_set, emitting, aliases,
                                       host_tokens, vias)
                        for cap, bound in sorted(reach):
                            caps_seen.add(cap)
                            caps_seen.add(bound)
                            held_strs.add(cap)
                            for via in sorted(vias.get((cap, bound), {"*"})):
                                tsv.append("\t".join(
                                    ["F", rel, c.name, stmt.key, svc, pm.name,
                                     cap, bound, via]))

            # approval-floor facts (AX/AE): each marked crossing's tokens and
            # its `with` edge, in a file that declares an approval-required
            # token (issue #1455).
            if approval_required:
                tsv.extend(approval_rows(rel, c, _ApprovalCtx(
                    require_map, bounds, em_set, handles, psvc, aliases,
                    extern_caps, host_tokens), svc_objs, psvc))
            # binding-uniqueness facts (BE, issue #1812): each scope's seed
            # names and its bind/enter/leave steps.
            tsv.extend(binding_rows(rel, c))

            calls: list[tuple[str, str, str, str]] = []
            kinds: list[str] = []
            terms: list[tuple[int, str, list[str], list[str]]] = []
            head_roots: set[str] = set()
            head_calls: list[tuple[str, str]] = []
            # the call-head roots of each SCOPE (issue #2744): the activation,
            # or one provide method `<key>.<method>`
            scope_heads: dict[str, set[str]] = {}
            cur_scope = ["activation"]

            def _term_heads(node: object, ctx: str = "plain") -> list[str]:
                found: list[tuple[str, str, str]] = []
                walk_calls(node, found, ctx)
                return [f"{root}.{chain}" if chain else root
                        for root, chain, _ in found]

            def effect_term(stmt: object, lets: dict) -> None:
                """The `effect` term of one bracket: its acquisition heads and
                the heads its `undo` spells or reaches. `lets` are the `let`
                bindings in view at the site."""
                primary = _term_heads(getattr(stmt, "acquire"))
                inverse = _term_heads(getattr(stmt, "undo"))
                # what the inverse reaches through an indirection (a
                # dispatched arrow, a passed reference, a bound value),
                # as `lower._walk_inverse_emissions` resolves it (#1792)
                for head in inverse_reach_heads(
                        getattr(stmt, "undo"), _InverseCtx(
                            lets, emitting, extern_class_of,
                            require_map, handles, psvc, aliases,
                            services)):
                    if head not in inverse:
                        inverse.append(head)
                    if "." in head:
                        op_boundaries[head] = bounds.get(
                            tuple(head.split(".", 1)), ("", []))[1]
                terms.append((len(terms), "effect", primary, inverse))

            def arm_terms(stmt: object, lets: dict) -> None:
                """The brackets under the `if`/`else` arms of one
                provide-method statement, each as its own `effect` term, in
                source order and at any depth of nested `if` (issue #3339).

                The checker registers such a bracket where it executes and
                judges it as it does at the method's top level
                (`lower._lower_control_stmt`, then the same step builder), so
                the site rules read it: the witnessed site `undo` rule (`SW`)
                and the inverse's teardown registrations (`U5`). Without a
                term of its own the bracket is only heads on the `if`
                statement's `raw` term, which no site rule reads, and a
                refusal there is the fatal `missed-G4`.

                The walk is the checker's: it stops at a `while`/`for` body
                and skips a `verified` bracket, both of which the checker
                refuses before it reaches the site, with a refusal that
                carries no guarantee code.
                The arm's calls are already on the record through the `if`
                statement's own term, so nothing is recorded twice. An arm's
                `let` is visible to the rest of that arm only."""
                if type(stmt).__name__ != "IfStmt":
                    return
                for arm in (getattr(stmt, "then", None),
                            getattr(stmt, "otherwise", None)):
                    scope = dict(lets)
                    for ms in arm or ():
                        if type(ms).__name__ == "LetStmt" \
                                and isinstance(getattr(ms, "name", None), str):
                            scope[ms.name] = ms.value
                        if isinstance(ms, (EffectStmt, LetEffect)):
                            if not getattr(ms, "verified", False):
                                effect_term(ms, scope)
                        else:
                            arm_terms(ms, scope)

            def classify_stmt(stmt: object) -> bool:
                """Classify one statement; True when it holds a G4-shaped
                violation: marker-presence != interface-declared emission."""
                nonlocal stmts
                stmts += 1
                if type(stmt).__name__ == "LetStmt" \
                        and isinstance(getattr(stmt, "name", None), str):
                    inv_lets[stmt.name] = stmt.value
                if isinstance(stmt, (EffectStmt, LetEffect)):
                    kinds.append("effect")
                    effect_term(stmt, inv_lets)
                    # effect-form calls are STILL plain context: an emission
                    # call whose pairing is an inverse is refused (the
                    # g4_unmarked_emission fixture) — only `emit` marks a
                    # crossing. So walk them into the record, not a discard.
                    local_calls: list[tuple[str, str, str]] = []
                    walk_calls(stmt, local_calls, "plain")
                    return _record(local_calls)
                if isinstance(stmt, EmitStmt):
                    kinds.append("emit")
                    terms.append((len(terms), "emit", _term_heads(stmt.expr, "emit"), []))
                    local_calls = []
                    walk_calls(stmt, local_calls, "emit")
                    return _record(local_calls)
                local_calls: list[tuple[str, str, str]] = []
                kind = "pure"
                if type(stmt).__name__ == "CallStmt":
                    for a in getattr(stmt, "args", []):
                        walk_calls(a, local_calls, "plain")
                    root, meth = getattr(stmt, "key"), getattr(stmt, "method")
                    local_calls.append((root, meth, "plain"))
                else:
                    walk_calls(stmt, local_calls, "plain")
                if type(stmt).__name__ not in ("CallStmt", "LetStmt"):
                    kind = "raw"
                terms.append((len(terms), kind, _term_heads(stmt), []))
                return _record(local_calls)

            def _record(local_calls: list[tuple[str, str, str]]) -> bool:
                saw_raw = False
                head_roots.update(root for root, _chain, _ctx in local_calls)
                scope_heads.setdefault(cur_scope[0], set()).update(
                    root for root, _chain, _ctx in local_calls)
                head_calls.extend((root, chain) for root, chain, _c in local_calls)
                for root, chain, ctx in local_calls:
                    res = _resolve_emission(root, chain, require_map, handles,
                                            psvc, aliases)
                    if res is None and not chain and root in emitting \
                            and ctx in HOST_MARKER_CONTEXTS:
                        # A HOST emission: a named call to an `emission`
                        # extern or to a fn reaching one. It has no service
                        # to resolve, so the row names the pseudo-service
                        # `@host`, which the oracle's `g4OK` reads as an
                        # emission; `_fn_emitting` never admits a witnessed,
                        # acquire or pure extern, so every such row IS one.
                        calls.append((root, HOST_SERVICE, root, ctx))
                        tsv.append("\t".join(
                            ["U", rel, c.name, ctx, root, HOST_SERVICE, root]))
                        if ctx != "emit":
                            saw_raw = True
                        continue
                    if res is None:
                        continue  # host/local/provide receiver: not a crossing
                    svc, meth = res
                    if meth not in services.get(svc, {}):
                        continue  # unknown method: the checker's business
                    em = services[svc][meth]
                    # `emitarg` is judged as `plain` is: the marker covers the
                    # head call alone (issue #1175), so an emission evaluated
                    # inside the head's argument list needs its own marker,
                    # and a marker written there (`emitnested`) is refused.
                    bad = ctx == "emitnested" or (ctx == "emit") != em
                    calls.append((root, svc, meth, ctx))
                    tsv.append(
                        "\t".join(["U", rel, c.name, ctx, root, svc, meth]))
                    if bad:
                        saw_raw = True
                return saw_raw

            # Activation body, then each provide method's body. The two passes
            # are DISJOINT: `classify_stmt` recurses generically, so letting the
            # first pass descend into a `provide` would classify every method
            # statement twice — a doubled census and a duplicated U row for
            # every provide-body crossing.
            # `inv_lets`: the `let` bindings in scope, read by an inverse that
            # dispatches a bound value. A method sees the activation's lets
            # and its own, its parameters shadowing both.
            inv_lets: dict[str, object] = {}
            cur_scope[0] = "activation"
            for stmt in c.body:
                if not isinstance(stmt, ProvideStmt):
                    classify_stmt(stmt)
            act_lets = dict(inv_lets)
            for stmt in c.body:
                if isinstance(stmt, ProvideStmt):
                    for pm in stmt.methods:
                        cur_scope[0] = f"{stmt.key}.{pm.name}"
                        inv_lets = {k: v for k, v in act_lets.items()
                                    if k not in pm.params}
                        for inner in pm.body:
                            classify_stmt(inner)
                            arm_terms(inner, inv_lets)
            tsv.extend(f"T\t{rel}\t{c.name}\t{k}" for k in kinds)
            # model placement and reach facts (MP/ME, issue #1811)
            mp_rows, mp_named = model_place_rows(rel, c, model_roles,
                                                 model_councils)
            tsv.extend(mp_rows)
            if mp_rows:
                file_has_mp = True
            tsv.extend(model_reach_rows(
                rel, c, model_roles, mp_named, held_strs,
                {root for root, chain in head_calls
                 if not chain and root in host_tokens},
                host_tokens, caps_seen))
            # declaration-rule facts (PS/IT/MC, issue #1809)
            op_calls = []
            for root, chain in head_calls:
                res = _resolve_emission(root, chain, require_map, handles,
                                        psvc, aliases)
                if res is not None and res[0] in services \
                        and "." not in res[1] and "[]" not in res[1]:
                    op_calls.append(res)
            tsv.extend(prelude_rows(rel, c, op_calls, psvc.get(c.name, {})))
            # async-colour facts (AS/AG, issue #1808)
            tsv.extend(async_rows(rel, c, _AsyncCtx(
                require_map, handles, psvc, aliases), svc_objs, psvc))
            # declared-access facts (GAS/GAU/GAL/GEV, issues #1807, #2744 and
            # #3838), per scope
            tsv.extend(access_rows(rel, c, scope_heads, file_root_kinds))
            # acquire-position facts (GAP, issue #3838): the let-effect bind
            # sites inside each provide-method body, with the acquisition
            # head's class
            tsv.extend(acquire_position_rows(rel, c, extern_class_of))
            for idx, kind, heads, inverse in terms:
                tsv.append("\t".join(["I", rel, c.name, str(idx), kind,
                                       ",".join(heads), ",".join(inverse)]))
            # witnessed-extern site `undo` facts (SW, issue #2098): one row
            # per effect site whose acquisition head is a `witnessed` extern,
            # read off the same `terms` the `I` rows above were built from.
            tsv.extend(sw_rows(rel, c.name, terms, extern_class_of))
            # body-step facts (AQ, issue 1166): the activation body in
            # order, one row per statement, each as the A2 rule sees it. The
            # oracle folds `RevL.A2.a2B` over them and the reference folds
            # the checker's rule over the same rows.
            for ord_, stmt in enumerate(c.body):
                tsv.append("\t".join(["AQ", rel, c.name, str(ord_),
                                       _a2_step(stmt)]))
            ff["components"][c.name] = {"calls": calls, "kinds": kinds}
        if file_has_mp:
            for origin in _model_route.CONFIDENTIALITY_ORIGINS:
                tsv.append("\t".join(["MO", rel, origin]))
        for name, caps in sorted(op_boundaries.items()):
            tsv.append("\t".join(["EX", rel, name, "emission", "-", "-",
                                   ",".join(caps)]))
        # IR facts (JR, issue #2739): the provision slots the LOWERED IR
        # document carries. Lowered the way `checker_code` does, through
        # `compile_files`, so a file with a `use` resolves and the document is
        # the one every CLI verb gets; `check_and_lower` on the bare parse
        # refused four such files and the rows silently skipped them. A file
        # the checker refuses has no document and so no row; a file it
        # ACCEPTS that yields none is a gate failure (`ir_coverage`), not an
        # absence.
        try:
            lowered = compile_files([str(REPO / rel)])
        except RevlError:
            lowered = None
        if lowered is not None:
            jr, foreign = ir_fact_rows(rel, lowered)
            if not jr:
                _IR_UNLOWERED.append(rel)
            if foreign:
                _IR_FOREIGN[rel] = foreign
            tsv.extend(jr)
        file_facts[rel] = ff
    # Z/Y decomposition rows go FIRST so the oracle can build its table in
    # one pass; the harness refuses a capability the checker cannot re-read.
    # The G7 scenario corpus is not extracted from `.rvl` text: a teardown
    # disposition is a property of a RUN, not of a manifest, so the facts are
    # the shape of one activation's stack and the verdict it unwound under
    # (`teardown_scenario_rows`). Both sides read them from this same TSV.
    return (cap_decomposition_rows(caps_seen) + tsv + teardown_scenario_rows()
            + recovery_scenario_rows() + split_scenario_rows(),
            file_facts, {
        "files": files, "components": comps, "statements": stmts,
        "refusals": refusals, "componentless": componentless,
    })


# ------------------------------------------------- G7 teardown dispositions

#: The registration seams a scenario can use, as (seam, model kind). The
#: model has ONE per-activation LIFO stack and no seam distinction; the
#: reference has two, and they are different code paths in
#: `backends/python/runtime.py`:
#:
#:  * `body` — the activation body yields the disposer, so cordis holds it
#:    and unwinds it LIFO. A `bracket` entry exists only here: an emitted
#:    bracket is a bare `lambda: <undo>` with no entry object.
#:  * `method` — a provide-method registered it (`transactional_method` /
#:    `compensation_method`), so it is parked on `_deferred_transactional` /
#:    `_deferred_compensations` and disposed by `drain` itself, newest-first
#:    (item 369's `reversed`). That loop is revl's OWN LIFO, not cordis's,
#:    which is why the seam is in the corpus at all.
_G7_SHAPES: tuple = (
    ("body", "bracket"),
    ("body", "transactional"),
    ("body", "compensation"),
    ("method", "transactional"),
    ("method", "compensation"),
)

_G7_CODE = {("body", "bracket"): "b", ("body", "transactional"): "t",
            ("body", "compensation"): "c",
            ("method", "transactional"): "T",
            ("method", "compensation"): "C"}

_G7_VERDICTS = ("commit", "abort", "halted")

#: Longest stack the scenario corpus enumerates. Three is the shortest
#: length at which the Phase-1/Phase-2 split, the LIFO order WITHIN a phase
#: and a mixed-seam stack are all observable at once.
_G7_DEPTH = 3


def _g7_stacks() -> list:
    """Every registration sequence up to `_G7_DEPTH`, body seams first.

    Enumerated, not hand-picked: an oracle row over cases someone chose is
    an oracle row over the cases they thought of. The body-before-method
    constraint is temporal, not cosmetic — a provide method runs AFTER its
    component activated, so a method-registered entry is always NEWER than
    every activation-body one, and a stack that interleaves them is a run
    that cannot happen.
    """
    body = [s for s in _G7_SHAPES if s[0] == "body"]
    method = [s for s in _G7_SHAPES if s[0] == "method"]
    out: list = []
    for total in range(1, _G7_DEPTH + 1):
        for nbody in range(total + 1):
            for bseq in itertools.product(body, repeat=nbody):
                for mseq in itertools.product(method, repeat=total - nbody):
                    out.append(list(bseq) + list(mseq))
    return out


def teardown_scenarios() -> list:
    """The G7 scenario corpus: `(scenario id, stack, verdict)` triples."""
    out = []
    for stack in _g7_stacks():
        code = "".join(_G7_CODE[s] for s in stack)
        for verdict in _G7_VERDICTS:
            out.append((f"g7/{verdict}/{code}", stack, verdict))
    return out


def teardown_scenario_rows() -> list:
    """The G7 fact rows: the stack shape and the verdict, nothing decided."""
    rows: list = []
    for scen, stack, verdict in teardown_scenarios():
        for i, (seam, kind) in enumerate(stack):
            rows.append(f"E\t{scen}\te{i}\t{kind}\t{seam}")
        rows.append(f"J\t{scen}\t{verdict}")
    return rows


class _G7Ctx:
    """The minimum a `Frame` reads off its context on a run with no WAL —
    the shape `tests/test_estop_443.py` drives it with. No timeline, so
    every entry carries `seq is None`, which is what a plain `revl run`
    really has."""


def _g7_inverse(label: str, ran: list):
    """One author inverse, named after its entry.

    It calls a CLOSURE variable, so its code object loads no globals and no
    attributes — which is what makes `runtime._named_call_method` /
    `_inverse_label` read the label back off `__name__` / `_revl_method`
    instead of off some incidental bytecode name. `_revl_method` is the
    same field `Frame.acquire` stamps on a bracket inverse, and it is the
    only way a bracket (which has no entry object) can be NAMED on the
    E-Stop inventory."""
    def _undo(*_args, **_kwargs):
        ran(label)
    _undo.__name__ = label
    _undo._revl_method = label
    return _undo


def teardown_observation(stack: list, verdict: str) -> tuple:
    """Drive `backends/python/runtime.py` over one scenario and report what
    the REFERENCE did: the labels whose inverse ran (in the order they
    ran), the labels it discharged, and the labels it stranded.

    Nothing here decides anything. The dispositions are read off the
    reference's own state — `_Transactional.discharged` / the E-Stop
    inventory `runtime.estop_residue()` builds — and the replay order is
    observed by the inverses themselves as they run.

    The teardown is driven exactly as the emitted body drives it:

      * `drain` is yielded LAST, so it is disposed FIRST — it settles the
        commit bit and disposes the method-registered entries;
      * the activation-body disposers then unwind newest-first, which is
        cordis's LIFO and the one part of the walk revl does not own (the
        harness stands in for cordis here, and says so);
      * `begin` is yielded FIRST, so it is disposed LAST — it is the
        post-unwind hook that drains Phase 2.

    An `abort` is the session-level flavour (`Frame.abort()` then `drain`),
    which is the only one a method-registered entry can reach: a mid-body
    raise never yields `drain`, so there are no method entries yet.
    """
    _g7_reset()
    ran: list = []
    frame = _rt.Frame(_G7Ctx(), "G7Probe")
    disposers: list = []          # the cordis disposer stack, in yield order
    entries: list = []            # (label, entry) for the ones with an object
    for i, (seam, kind) in enumerate(stack):
        label = f"e{i}"
        undo = _g7_inverse(label, ran.append)
        if seam == "body" and kind == "bracket":
            disposers.append(frame._guard(undo))
        elif seam == "body" and kind == "transactional":
            entry = frame.transactional(undo, {"witness": label})
            entries.append((label, entry))
            disposers.append(frame._guard(entry))
        elif seam == "body" and kind == "compensation":
            entry = frame.compensation(undo)
            entries.append((label, entry))
            disposers.append(frame._guard(entry))
        elif seam == "method" and kind == "transactional":
            entries.append((label, frame.transactional_method(undo, {"witness": label})))
        elif seam == "method" and kind == "compensation":
            entries.append((label, frame.compensation_method(undo)))
        else:  # pragma: no cover — the shape table is closed
            raise SystemExit(f"differential oracle: unknown G7 seam {seam}/{kind}")

    if verdict == "halted":
        _rt.estop("differential oracle scenario", operator="oracle")
    elif verdict == "abort":
        frame.abort()
    frame.drain()
    for disposer in reversed(disposers):
        disposer()
    frame.begin()

    discharged = sorted(l for l, e in entries if getattr(e, "discharged", False))
    stranded = sorted(r.get("method") for r in _rt.estop_residue()
                      if r.get("method") is not None)
    _g7_reset()
    return list(ran), discharged, stranded


def _g7_reset() -> None:
    """No halt and no frame leaks between scenarios. The E-Stop is
    process-global BY DESIGN (a halt that stopped one activation would not
    be a halt), so the live-frame registry has to be reset too or one
    scenario's frames land on the next scenario's inventory —
    `tests/test_estop_443.py` keeps the same discipline."""
    _rt.clear_estop()
    _rt.arm_estop_latch(None)
    _rt._LIVE_FRAMES.clear()


def teardown_coverage(observed: dict) -> list[str]:
    """The non-vacuity ratchet for the G7 row (roadmap item 429's lesson).

    An oracle row that has never been seen to fail is not evidence, and the
    cheapest way for a row to never fail is to agree over a shape the
    corpus does not reach. The formal-layer audit found exactly that: the
    capability-ceiling half of the `W` row agreed VACUOUSLY, because no
    corpus file declared an integer parameter, so the `ceilingOKB` branch
    the theorems are about was never entered.

    So this row states, and enforces, what the corpus must actually have
    EXERCISED — measured on the REFERENCE's observations, not on the
    model's predictions, because a model that computed nothing would
    otherwise satisfy its own coverage claim. Each clause below is a
    property some plausible defect would remove:

      * every verdict and every entry kind reached at all;
      * both registration seams reached, so `drain`'s own `reversed` loop
        (item 369) is under the row and not just cordis's unwind;
      * a replay of length >= 2 whose order is NOT registration order, so
        LIFO is distinguishable from FIFO — the direct analogue of the
        missing integer parameter;
      * a compensation that ran strictly AFTER a phase-1 inverse, so the
        two-phase split is distinguishable from one interleaved pass;
      * a non-empty discharge and a non-empty stranded column, so the two
        non-replay dispositions are inhabited;
      * a scenario whose replay set is a PROPER subset of its stack, so
        "everything replays" would be visible.

    Returns findings, which the caller treats as gate failures — a corpus
    that stopped covering a clause is a row that quietly stopped biting.
    """
    seen_verdicts: set = set()
    seen_kinds: set = set()
    seen_seams: set = set()
    order_witness = phase_witness = discharge_witness = None
    strand_witness = proper_subset_witness = None
    for scen, stack, verdict in teardown_scenarios():
        row = observed.get(scen)
        if row is None:
            return [f"teardown coverage: no observation for {scen}"]
        ran, discharged, stranded = row
        seen_verdicts.add(verdict)
        for seam, kind in stack:
            seen_kinds.add(kind)
            seen_seams.add(seam)
        labels = [f"e{i}" for i in range(len(stack))]
        if len(ran) >= 2 and list(ran) != [l for l in labels if l in set(ran)]:
            order_witness = order_witness or (scen, ran)
        comp = {f"e{i}" for i, (_s, k) in enumerate(stack) if k == "compensation"}
        other = {f"e{i}" for i, (_s, k) in enumerate(stack) if k != "compensation"}
        if comp & set(ran) and other & set(ran):
            first_comp = min(ran.index(x) for x in comp & set(ran))
            last_other = max(ran.index(x) for x in other & set(ran))
            if first_comp > last_other:
                phase_witness = phase_witness or (scen, ran)
        if discharged:
            discharge_witness = discharge_witness or (scen, discharged)
        if stranded:
            strand_witness = strand_witness or (scen, stranded)
        if ran and len(ran) < len(stack):
            proper_subset_witness = proper_subset_witness or (scen, ran)

    findings: list[str] = []
    if seen_verdicts != set(_G7_VERDICTS):
        findings.append(f"teardown coverage: verdicts {sorted(seen_verdicts)} "
                        f"!= {sorted(_G7_VERDICTS)}")
    want_kinds = {k for _s, k in _G7_SHAPES}
    if seen_kinds != want_kinds:
        findings.append(f"teardown coverage: kinds {sorted(seen_kinds)} "
                        f"!= {sorted(want_kinds)}")
    if seen_seams != {"body", "method"}:
        findings.append(f"teardown coverage: seams {sorted(seen_seams)} "
                        "!= ['body', 'method']")
    for label, witness in (("LIFO is not FIFO", order_witness),
                           ("phase 2 runs after phase 1", phase_witness),
                           ("some entry is discharged", discharge_witness),
                           ("some entry is stranded", strand_witness),
                           ("some replay set is a proper subset",
                            proper_subset_witness)):
        if witness is None:
            findings.append(f"teardown coverage: NO witness that {label} — "
                            "the row would agree vacuously")
    if not findings:
        print(f"teardown coverage: {len(observed)} scenarios, all "
              f"{len(_G7_VERDICTS)} verdicts x {len(want_kinds)} kinds x 2 "
              f"seams; LIFO={order_witness[0]} phase2={phase_witness[0]} "
              f"discharge={discharge_witness[0]} strand={strand_witness[0]} "
              f"subset={proper_subset_witness[0]}")
    return findings


# ------------------------------------------- A8/R4 crash-recovery dispositions
#
# The G7 rows above are about a teardown that RUNS in one process. These are
# about what a FRESH process concludes from a durable log after the old one
# died: A8's commit/abort discharge across a crash cut, and R4's residue
# surface. Both had real Lean theorems and no oracle row until item 210, so
# both were checked against the design documents rather than against
# `src/revl` (`formal/STATUS.md`).
#
# The corpus is therefore not extracted from `.rvl` text either. A recovery
# verdict is a property of a durable LOG, so the facts are the records of one
# WAL — the constructors of `RevL.Lemmas.Rec`, one row each, in append order —
# plus the re-issue oracle 243 rule 6 makes fallible. The reference side
# WRITES those records as a real JSON-Lines WAL and calls
# `revl.recovery.recover` over it; nothing here decides anything.

#: One content record shape, as (code, builder). `dx` differs from `dT` only in
#: that its re-issue FAILS, which is what puts `Disp.residue .restoreFailed`
#: under the row (243 rule 6: the inverse is fallible, and the model carries
#: that as the `ok` oracle rather than assuming success).
_WAL_SHAPES: tuple = (
    ("dt", ("descriptor", "transactional", False)),   # undeclared inverse
    ("dT", ("descriptor", "transactional", True)),    # declared idempotent
    ("dx", ("descriptor", "transactional", True)),    # ... whose re-issue fails
    ("dc", ("descriptor", "compensation", False)),    # 247: never confirmed
    ("em", ("effect", False, False, False)),          # in-process: moot
    ("er", ("effect", True, True, False)),            # reconstructible, undeclared
    ("eR", ("effect", True, True, True)),             # reconstructible, declared
    ("eu", ("effect", True, False, False)),           # closure-only: residue
    ("dq", ("deferred",)),                            # 245 class-(b) queue entry
)

#: The seqs whose inverse fails on re-issue are exactly the `dx` ones. Only the
#: transactional Phase-1 path in `_roll_back` guards the apply with a `try`
#: (243 rule 6), so a failing inverse in any other family would crash recover
#: rather than be reported — which is itself the reference's answer, and not
#: the branch this row is about.
_WAL_FAILING_SHAPE = "dx"

#: Longest log the scenario corpus enumerates. Two content records is the
#: shortest length at which one seq can be committed while another is rolled
#: back in the same run (`RevL.A8.mixed_disposition_admitted`).
_WAL_DEPTH = 2

#: The trailing decision record, if any. `recover`'s if-chain reads them in
#: this order: fork-frozen, then the terminal marker, then commit-approved,
#: then roll back. `aborted` is not a decision — it is the in-process abort's
#: COMPLETION record, which is what tells a completed abort from a crashed one
#: for a fenced inverse (item 309 follow-up).
_WAL_TRAILERS = ("none", "aborted", "complete", "approved", "both",
                 "forkfrozen")

#: The trailers after which a queued emission can have a flush outcome: only a
#: session that was approved flushes its queue, so `commit-approved` is the
#: point after which each fire leaves a `flushed` record (its host body
#: returned), a `flush-residue` record (it raised), or nothing (the process
#: died first). `both` is the whole commit: approved, the flush, then the
#: terminal marker. `complete` alone carries no approval, so its queue was
#: never flushed and is dropped.
_WAL_FLUSH_TRAILERS = ("approved", "both")

#: What one queued emission's flush left behind: nothing, `flushed`, or
#: `flush-residue`. One letter per `deferred-emission` record in the log, in
#: queue order, is part of the scenario's name.
_WAL_FLUSH_STATES = "nfr"


def _wal_logs() -> list:
    """Every log the corpus enumerates: `(name, records, failing seqs)`.

    Enumerated, not hand-picked, for the reason `_g7_stacks` is: an oracle row
    over cases someone chose is an oracle row over the cases they thought of.
    The content records come first (a body's own records), then the recovery
    bookkeeping a runtime writes over them — a durable `discharge` set, the
    at-most-once fences, and the trailing decision record. That IS the append
    order a real run produces, and every prefix of it is a crash cut, which is
    what `RevL.A8.crash_cut_converges` quantifies over.
    """
    out: list = []
    for depth in range(1, _WAL_DEPTH + 1):
        for content in itertools.combinations_with_replacement(_WAL_SHAPES, depth):
            seqs = list(range(1, depth + 1))
            base = [(shape[1], seq) for shape, seq in zip(content, seqs)]
            failing = [seq for shape, seq in zip(content, seqs)
                       if shape[0] == _WAL_FAILING_SHAPE]
            queued = [seq for shape, seq in zip(content, seqs)
                      if shape[0] == "dq"]
            code = "".join(shape[0] for shape in content)
            for dis_name, dis in (("d0", ()), ("d1", (seqs[:1],)), ("dA", (seqs,))):
                for fen_name, fen in (("f0", ()), ("fA", tuple(seqs))):
                    for trailer in _WAL_TRAILERS:
                        # a flush outcome exists only after an approval, and
                        # only for a queued emission: every other scenario
                        # carries one state, `n` per queued emission
                        flushed_after = trailer in _WAL_FLUSH_TRAILERS
                        states = (itertools.product(_WAL_FLUSH_STATES,
                                                    repeat=len(queued))
                                  if flushed_after and queued
                                  else [("n",) * len(queued)])
                        for state in states:
                            records = list(base)
                            records += [(("discharge", tuple(d)), None) for d in dis]
                            records += [(("fence",), s) for s in fen]
                            if trailer in _WAL_FLUSH_TRAILERS:
                                records.append((("marker", "approved"), None))
                            for flush, seq in zip(state, queued):
                                if flush == "f":
                                    records.append((("flushed",), seq))
                                elif flush == "r":
                                    records.append((("flushresidue",), seq))
                            if trailer == "both":
                                records.append((("marker", "complete"), None))
                            elif trailer not in ("none", "approved"):
                                records.append((("marker", trailer), None))
                            flush_name = "".join(state) or "-"
                            name = (f"a8r4/{code}/{dis_name}/{fen_name}/"
                                    f"{flush_name}/{trailer}")
                            out.append((name, records, failing))
    return out


def recovery_scenario_rows() -> list:
    """The A8/R4 fact rows: the WAL's records and the re-issue oracle, in
    append order. Nothing decided."""
    rows: list = []
    for name, records, failing in _wal_logs():
        for spec, seq in records:
            kind = spec[0]
            if kind == "descriptor":
                rows.append(f"L\t{name}\tdescriptor\t{seq}\t{spec[1]}\t"
                            f"{int(spec[2])}")
            elif kind == "effect":
                rows.append(f"L\t{name}\teffect\t{seq}\t{int(spec[1])}\t"
                            f"{int(spec[2])}\t{int(spec[3])}")
            elif kind == "deferred":
                rows.append(f"L\t{name}\tdeferred\t{seq}")
            elif kind == "flushed":
                rows.append(f"L\t{name}\tflushed\t{seq}")
            elif kind == "flushresidue":
                rows.append(f"L\t{name}\tflushresidue\t{seq}")
            elif kind == "discharge":
                rows.append(f"L\t{name}\tdischarge\t"
                            + ",".join(str(s) for s in spec[1]))
            elif kind == "fence":
                rows.append(f"L\t{name}\tfence\t{seq}")
            elif kind == "marker":
                rows.append(f"L\t{name}\tmarker\t{spec[1]}")
            else:  # pragma: no cover — the shape table is closed
                raise SystemExit(f"differential oracle: unknown WAL record {spec}")
        for seq in failing:
            rows.append(f"L\t{name}\tfails\t{seq}")
        rows.append(f"L\t{name}\trun")
    return rows


class _ProbeWorld(recovery.DictWorld):
    """`recovery.DictWorld`, watching what recover actually APPLIES.

    The report names what recover DECIDED; this names what it DID. The
    distinction is load-bearing exactly once: a fenced inverse resolved by a
    durable `aborted` record lands on `transactionalRolledBack` and is NOT
    applied (re-applying a completed abort's Phase 1 would be the double-apply
    the fence exists to prevent), so reading the applied set off the report
    would report an apply that never happened.

    A seq in `failing` raises on re-issue — 243 rule 6's fallible inverse, the
    `ok` oracle the model carries as a parameter. The attempt is recorded
    BEFORE the raise, because the attempt is what happened.
    """

    def __init__(self, failing) -> None:
        super().__init__()
        self.failing = set(failing)
        self.applied: list = []

    @staticmethod
    def _seq(op: dict) -> int:
        # The seq rides in the receiver the corpus built the call from, so it
        # is transported by the reference's own descriptor rather than by a
        # parallel bookkeeping list.
        return int(str(op.get("receiver"))[1:])

    def apply_inverse(self, op: dict) -> None:
        seq = self._seq(op)
        self.applied.append(seq)
        if seq in self.failing:
            raise RuntimeError(f"the re-issued inverse for seq {seq} failed")
        super().apply_inverse(op)

    def apply_compensation(self, op: dict) -> None:
        self.applied.append(self._seq(op))
        super().apply_compensation(op)


def _wal_record_json(spec: tuple, seq) -> dict:
    """One `RevL.Lemmas.Rec` as the JSON-Lines record `revl.wal.read_wal`
    reads. The seq rides in three places the reference itself carries through:
    the call's `receiver` (so `World.key` names it), the record's
    `origin.method` (so the residue schema's `crossing.method` names it), and
    the `label`. Nothing else about these records is load-bearing."""
    kind = spec[0]
    if kind == "descriptor":
        return {"record": "discharge-descriptor", "seq": seq, "entry": spec[1],
                "call": {"receiver": f"r{seq}", "method": "undo", "args": []},
                "origin": {"key": f"k{seq}", "method": str(seq), "args": []},
                "undo_idempotent": spec[2]}
    if kind == "effect":
        _k, boundary, reconstructible, idem = spec
        out = {
            "record": "effect", "seq": seq, "component": "Probe",
            "label": str(seq), "kind": "boundary",
            "boundary": {"class": "b",
                         "referent": "process-crossing" if boundary
                                     else "in-process",
                         "detail": {"key": f"k{seq}", "method": str(seq),
                                    "args": []}},
            "origin": {"key": f"k{seq}", "method": str(seq), "args": []},
        }
        out["inverse"] = (
            {"reconstructible": True, "undo_idempotent": idem,
             "op": {"receiver": f"r{seq}", "method": "undo", "args": []}}
            if reconstructible else
            {"reconstructible": False, "reason": "closure-only inverse"})
        return out
    if kind == "deferred":
        return {"record": "deferred-emission", "seq": seq,
                "call": {"receiver": f"r{seq}", "method": "fire", "args": []},
                "origin": {"key": f"k{seq}", "method": str(seq), "args": []}}
    if kind == "flushed":
        return {"record": "flushed", "seq": seq}
    if kind == "flushresidue":
        return {"record": "flush-residue", "seq": seq,
                "error": {"type": "RuntimeError",
                          "message": "the host body raised at flush"}}
    if kind == "discharge":
        return {"record": "discharge", "discharged": list(spec[1])}
    if kind == "fence":
        return {"record": "replay-fence", "seq": seq}
    if kind == "marker":
        return {"record": {"approved": "commit-approved", "aborted": "aborted",
                           "forkfrozen": "fork-frozen",
                           "complete": "activation-complete"}[spec[1]]}
    raise SystemExit(f"differential oracle: unknown WAL record {spec}")   # pragma: no cover


#: `recover`'s verdict string -> the model's `RevL.Lemmas.Outcome` name. Only
#: these three; a fourth verdict (`roll-forward-refused`,
#: `roll-forward-needs-approval`) needs a session and a snapshot, which this
#: corpus never supplies, and is outside the model.
_WAL_VERDICTS = {"rolled-back": "rolledBack", "rolled-forward": "rolledForward",
                 "fork-retired": "forkRetired"}

#: What the REFERENCE was seen to do, per scenario, for the non-vacuity
#: ratchet. Filled by `recovery_observation`; read by `recovery_coverage`.
#: Kept beside the compared verdicts rather than inside them because these are
#: evidence the row BITES, not claims either side makes.
_RECOVERY_MARKS: dict = {}


def _recover_records(records: list, world: "_ProbeWorld") -> dict:
    """Write `records` as a real WAL and run `revl.recovery.recover` over it
    against `world`; return recover's report. Nothing here decides anything."""
    handle, path = tempfile.mkstemp(suffix=".wal", prefix="revl-oracle-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(json.dumps({"record": "header", "walVersion": WAL_VERSION,
                                  "generation": 1,
                                  "guarantee": WAL_GUARANTEE}) + "\n")
            for spec, seq in records:
                out.write(json.dumps(_wal_record_json(spec, seq)) + "\n")
        return recovery.recover(path, world=world)
    finally:
        os.unlink(path)


def _rolled_back_residue(report: dict, name: str) -> list:
    """The seq of every record in a roll-back's `residue.outstanding`, read off
    the merged residue schema's own `crossing.method`."""
    residue = []
    for rec in report["residue"]["outstanding"]:
        seq = (rec.get("crossing") or {}).get("method")
        if seq is None:  # pragma: no cover, every record carries a crossing
            raise SystemExit(
                f"differential oracle: unnamed residue record in {name}")
        residue.append(int(seq))
    return residue


def _flush_reading(report: dict) -> tuple:
    """The roll-forward's reading of the deferral queue, as `(flushed seqs,
    owed seqs)` in the order recover lists them: the activation-complete route
    carries them under `deferrals`, the approved-window route under `flushed` /
    `owedFlushes`. Both walk the `deferred-emission` records in log order."""
    deferrals = report.get("deferrals")
    if deferrals is not None:
        flushed, owed = deferrals["flushed"], deferrals["owed"]
    else:
        flushed, owed = report["flushed"], report["owedFlushes"]
    return ([int(e["seq"]) for e in flushed], [int(e["seq"]) for e in owed])


def recovery_observation(name: str, records: list, failing: list) -> tuple:
    """Write one scenario's records as a real WAL and run `revl.recovery`
    over it; report `(outcome, applied seqs, residue seqs, flushed seqs, owed
    seqs)`.

    Nothing here decides anything. The outcome is recover's own verdict, the
    applied set is what it actually put through `World.apply_inverse` /
    `apply_compensation`, and the residue is the seq of every record in
    `residue.outstanding` — read off the merged residue schema's own
    `crossing.method`.

    The residue column is `None` for a verdict other than `rolled-back`:
    `RevL.Lemmas.reported` models the ROLL-BACK path's surface and R4 is
    stated under `outcome L = .rolledBack`. The flushed and owed columns are
    the roll-forward's own surface, the reading of the deferral queue
    (`RevL.Lemmas.deferralView`), so they are `None` outside a roll-forward.
    """
    world = _ProbeWorld(failing)
    report = _recover_records(records, world)

    verdict = _WAL_VERDICTS.get(report["verdict"])
    if verdict is None:  # pragma: no cover, the corpus supplies no session
        raise SystemExit(
            f"differential oracle: recover returned {report['verdict']!r} for "
            f"{name}, which is outside the model's three outcomes")
    residue = (_rolled_back_residue(report, name)
               if verdict == "rolledBack" else None)
    flushed = owed = None
    if verdict == "rolledForward":
        flushed, owed = _flush_reading(report)
    _RECOVERY_MARKS[name] = _recovery_marks(report, world, records)
    return (verdict, sorted(world.applied),
            None if residue is None else sorted(residue), flushed, owed)


def _recovery_marks(report: dict, world: "_ProbeWorld", records: list) -> frozenset:
    """The behaviours this scenario was SEEN to exercise, off the reference's
    own report. Evidence for `recovery_coverage`, never a compared verdict."""
    marks = set()
    outstanding = report.get("residue", {}).get("outstanding") or []
    kinds = {rec.get("kind") for rec in outstanding}
    if world.applied:
        marks.add("applied")
    if report.get("fencedDeferred"):
        marks.add("fenced-refusal")
    if any(d.get("retained") for d in report.get("dischargedSkipped") or []):
        marks.add("committed-retained")
    if any(d.get("replay") == "free"
           for d in (report.get("ran") or [])
           + (report.get("transactionalRolledBack") or [])):
        marks.add("free-replay")
    if any(d.get("replay") == "abort-phase1"
           for d in report.get("transactionalRolledBack") or []):
        marks.add("abort-resolved")
    if report.get("moot"):
        marks.add("moot")
    if report.get("droppedDeferred"):
        marks.add("dropped")
    if report["verdict"] == "rolled-forward":
        deferrals = report.get("deferrals")
        owed = (deferrals["owed"] if deferrals is not None
                else report.get("owedFlushes") or [])
        flushed = (deferrals["flushed"] if deferrals is not None
                   else report.get("flushed") or [])
        if flushed:
            marks.add("flush-confirmed")
        if any(o.get("outcome") == "failed" for o in owed):
            marks.add("flush-raised")
        if any(o.get("outcome") == "not-attempted" for o in owed):
            marks.add("flush-unattempted")
        if deferrals is not None and deferrals["dropped"]:
            marks.add("flush-dropped")
    if report.get("compensationsReissued"):
        marks.add("compensation-reissued")
    marks |= {f"residue:{k}" for k in kinds if k}
    if report["verdict"] == "rolled-back" and not outstanding and records:
        marks.add("clean-abort")
    return frozenset(marks)


def recovery_coverage(observed: dict) -> list[str]:
    """The non-vacuity ratchet for the A8/R4 row (roadmap items 429 / 210).

    Same discipline as `teardown_coverage`, and for the same reason: the
    formal-layer audit found the `W` row's capability-ceiling half agreeing
    VACUOUSLY over a corpus that declared no integer parameter, and a new row
    is worth nothing until it is known to bite. Each clause below is a
    behaviour of the REFERENCE — never of the model, which would otherwise
    satisfy its own coverage claim by computing nothing — that some plausible
    defect would remove:

      * all three outcomes reached, and both roll-forward routes (the terminal
        marker and item 245's approved window), so `outcome`'s if-chain is
        exercised rather than assumed;
      * a run that APPLIED an inverse and a roll-back that applied NONE, so
        "replays the abort" is distinguishable from "replays nothing";
      * a committed seq RETAINED (`A8.committed_transaction_is_retained`) and
        a fenced undeclared inverse REFUSED (item 309 §3a's at-most-once),
        which are the two ways the applied set shrinks below the log;
      * a declared-idempotent inverse applied FREELY over a durable fence,
        which is the other half of 309 and the only thing that tells the
        `idem` field apart from a constant;
      * a fenced inverse RESOLVED by a durable `aborted` record, the branch
        that tells a completed abort from a crashed one;
      * every residue kind the model can produce — unreconstructible,
        compensation, fenced, restore-failed — inhabited, and a CLEAN abort
        over a non-empty log, which is R4's headline
        (`abort_leaves_no_residue`) and the one shape a model that reported
        everything would fail.

    Returns findings, which the caller treats as gate failures.
    """
    want_outcomes = {"rolledBack", "rolledForward", "forkRetired"}
    seen_outcomes: set = set()
    seen_marks: set = set()
    forward_routes: set = set()
    empty_rollback = None
    for name, records, _failing in _wal_logs():
        row = observed.get(name)
        if row is None:
            return [f"recovery coverage: no observation for {name}"]
        outcome, applied, _residue, _flushed, _owed = row
        seen_outcomes.add(outcome)
        seen_marks |= _RECOVERY_MARKS.get(name, frozenset())
        if outcome == "rolledForward":
            forward_routes.add(name.rsplit("/", 1)[1])
        if outcome == "rolledBack" and not applied and records:
            empty_rollback = empty_rollback or name

    findings: list[str] = []
    if seen_outcomes != want_outcomes:
        findings.append(f"recovery coverage: outcomes {sorted(seen_outcomes)} "
                        f"!= {sorted(want_outcomes)}")
    if forward_routes != {"complete", "approved", "both"}:
        findings.append("recovery coverage: roll-forward routes "
                        f"{sorted(forward_routes)} != "
                        "['approved', 'both', 'complete']")
    if empty_rollback is None:
        findings.append("recovery coverage: NO roll-back that applied nothing "
                        "over a non-empty log — the row would agree vacuously")
    want_marks = {
        "applied", "fenced-refusal", "committed-retained", "free-replay",
        "abort-resolved", "moot", "dropped", "compensation-reissued",
        "clean-abort", "residue:unreconstructible", "residue:fenced-residue",
        "residue:restore-residue", "residue:compensation-residue",
        # issue #2740: the roll-forward's reading of the deferral queue
        "flush-confirmed", "flush-raised", "flush-unattempted", "flush-dropped",
    }
    for mark in sorted(want_marks - seen_marks):
        findings.append(f"recovery coverage: NO witness of `{mark}` — the row "
                        "would agree over a branch the corpus never reaches")
    if not findings:
        print(f"recovery coverage: {len(observed)} WAL scenarios, all 3 outcomes "
              f"x 2 roll-forward routes x {len(want_marks)} reference "
              f"behaviours; empty-rollback={empty_rollback}")
    return findings


# --------------------------------------- A8 split-step crash cuts (issue #2740)
#
# `RevL.Lemmas.SemStep.witnessed` appends the descriptor and creates the
# referent in one step. The runtime does not: the emitted call site runs the
# forward extern and only on its `Ok` branch registers the inverse, and
# `Frame.transactional` writes the discharge-descriptor
# (`backends/python/emit.py` `_witnessed_step`, `runtime.py`). Between the two
# there is a window in which the mutation is in the world and no record names
# it. `RevL.Lemmas.SplitStep` splits the step into `mutate` then `record`, and
# every crash cut of a split run is one configuration of it.
#
# The corpus is therefore not a list of logs somebody chose: it is every crash
# cut of every body over `W` (a witnessed mutation with a declared-idempotent
# inverse), `U` (the same, undeclared) and `E` (an emission), up to three
# steps. The model side runs `splitRun` for `cut` steps. The reference side
# performs the same actions in the order the runtime performs them against a
# `DictWorld` that survives the crash, writes the records that reached the log
# into a real WAL, and runs `revl.recovery.recover` over it.

#: The step codes a split body is spelled in, and the longest body.
_SPLIT_STEPS = ("W", "U", "E")
_SPLIT_DEPTH = 3

#: What the REFERENCE was seen to do, per split scenario, for the non-vacuity
#: ratchet. Evidence the row BITES, not a claim either side makes.
_SPLIT_MARKS: dict = {}

#: The order the reference performs a witnessed step in: `runtime` (the extern
#: returns, then the descriptor is written, as the emitted call site orders
#: them) or `record-first`, the MUTANT in which the descriptor is written ahead
#: of the extern. `REVL_FORMAL_SPLIT_ORDER=record-first sh formal/scripts/
#: run_gate.sh` runs the whole differential with the mutant reference, which is
#: how the SK row is shown to fail: the model's `SplitStep` is the real order,
#: so the two sides disagree at every cut inside a window.
_SPLIT_ORDER = os.environ.get("REVL_FORMAL_SPLIT_ORDER", "runtime")
if _SPLIT_ORDER not in ("runtime", "record-first"):  # pragma: no cover
    raise SystemExit("REVL_FORMAL_SPLIT_ORDER must be `runtime` or `record-first`")


def _split_actions(codes: tuple, order: str = "") -> list:
    """The actions of one split body, in the order the runtime performs them.

    A witnessed step is two actions: the forward extern returns (the referent
    is in the world) and then the descriptor is written. An emission is one:
    the crossing and its `effect` record. `order="record-first"` is the
    MUTANT, the descriptor written ahead of the extern, which is what the
    window would be if the runtime logged first. It is only ever chosen on
    purpose, by an explicit argument or `REVL_FORMAL_SPLIT_ORDER`, so a test
    or a run can show the row tells the two orders apart. This function does
    not run the runtime: the order is anchored to the emitted call site by
    `tests/test_formal_split_window_2740.py`, and what the row compares is the
    MODEL's split run against what `recover` does over the cut."""
    order = order or _SPLIT_ORDER
    actions: list = []
    for index, code in enumerate(codes):
        seq = index + 1
        if code in ("W", "U"):
            record = ("record", ("descriptor", "transactional", code == "W"), seq)
            mutate = ("mutate", seq)
            actions += [record, mutate] if order == "record-first" \
                else [mutate, record]
        elif code == "E":
            actions.append(("emit", seq))
        else:  # pragma: no cover, the step table is closed
            raise SystemExit(f"differential oracle: unknown split step {code!r}")
    return actions


def _split_scenarios() -> list:
    """Every crash cut of every split body: `(name, step codes, cut)`. A cut of
    `k` is the process dying after the first `k` actions, so `0` is a crash
    before anything ran and the full length is a crash after the last record
    and before any teardown."""
    out: list = []
    for depth in range(1, _SPLIT_DEPTH + 1):
        for codes in itertools.product(_SPLIT_STEPS, repeat=depth):
            for cut in range(len(_split_actions(codes)) + 1):
                out.append((f"a8split/{''.join(codes)}/{cut}", codes, cut))
    return out


def split_scenario_rows() -> list:
    """The SK fact rows: one per crash cut. Nothing decided."""
    return [f"SK\t{name}\t{','.join(codes)}\t{cut}"
            for name, codes, cut in _split_scenarios()]


def split_observation(name: str, codes: tuple, cut: int,
                      order: str = "") -> tuple:
    """Run the first `cut` actions of a split body, crash, and let
    `revl.recovery.recover` read what survived.

    The world is a `DictWorld` whose referents persist across the crash, which
    is what "the mutation landed" means; the WAL holds only the records the
    actions wrote. Reports `(outcome, applied seqs, residue seqs, remaining
    seqs)`, the last being the referents still in the world after recover.
    Nothing here decides anything: every column is read off what recover did."""
    world = _ProbeWorld([])
    records: list = []
    for action in _split_actions(codes, order)[:cut]:
        if action[0] == "mutate":
            world.seed(f"r{action[1]}:")
        elif action[0] == "record":
            records.append((action[1], action[2]))
        else:  # emit: the crossing lands and its `effect` record is written
            world.seed(f"r{action[1]}:")
            records.append((("effect", True, False, False), action[1]))
    report = _recover_records(records, world)
    verdict = _WAL_VERDICTS.get(report["verdict"])
    if verdict is None:  # pragma: no cover, the corpus supplies no session
        raise SystemExit(
            f"differential oracle: recover returned {report['verdict']!r} for "
            f"{name}, which is outside the model's three outcomes")
    residue = (_rolled_back_residue(report, name)
               if verdict == "rolledBack" else None)
    remaining = sorted(int(k[1:-1]) for k in world.state if k.startswith("r"))
    order = order or _SPLIT_ORDER
    if order == _SPLIT_ORDER:
        # a probe in the OTHER order (a test showing the row tells the two
        # apart) must not overwrite what the configured sweep observed
        _SPLIT_MARKS[name] = _split_marks(codes, cut, order, world, remaining,
                                          residue)
    return (verdict, tuple(sorted(world.applied)),
            None if residue is None else tuple(sorted(residue)),
            tuple(remaining))


def _split_marks(codes: tuple, cut: int, order: str, world: "_ProbeWorld",
                 remaining: list, residue) -> frozenset:
    """The behaviours one split cut was SEEN to exercise, off the reference's
    own outcome. Evidence for `split_coverage`, never a compared verdict."""
    marks = set()
    actions = _split_actions(codes, order)
    done = actions[:cut]
    mutated = {a[1] for a in done if a[0] == "mutate"}
    recorded = {a[2] for a in done if a[0] == "record"}
    orphans = (mutated - recorded) & set(remaining)
    emitted = {a[1] for a in done if a[0] == "emit"}
    if orphans:
        marks.add("orphan-survives")
        if emitted:
            marks.add("orphan-beside-emission")
        if any(codes[seq - 1] == "U" for seq in orphans):
            marks.add("orphan-undeclared")
        if any(codes[seq - 1] == "W" for seq in orphans):
            marks.add("orphan-declared")
    if world.applied and not remaining:
        marks.add("exact-revert")
    if world.applied and orphans:
        marks.add("revert-beside-orphan")
    if not done:
        marks.add("empty-cut")
    return frozenset(marks)


def split_coverage(observed: dict) -> list[str]:
    """The non-vacuity ratchet for the SK row (issue #2740).

    Each clause is a behaviour of the REFERENCE, never of the model, that a
    plausible defect would remove, so the row cannot agree over a corpus that
    never reaches the window:

      * a crash INSIDE the window leaves a referent that recover neither
        applied nor reported, for a declared and for an undeclared inverse,
        and beside an emission, which is the case where the residue column and
        the surviving world differ;
      * a crash OUTSIDE the window reverts exactly, and one reverts the
        referents it can see while the orphan stays;
      * a crash before anything ran leaves nothing.

    Returns findings, which the caller treats as gate failures."""
    want = {"orphan-survives", "orphan-declared", "orphan-undeclared",
            "orphan-beside-emission", "exact-revert", "revert-beside-orphan",
            "empty-cut"}
    scenarios = _split_scenarios()
    findings: list[str] = []
    seen: set = set()
    for name, _codes, _cut in scenarios:
        if observed.get(name) is None:
            return [f"split coverage: no observation for {name}"]
        seen |= _SPLIT_MARKS.get(name, frozenset())
    for mark in sorted(want - seen):
        findings.append(f"split coverage: NO witness of `{mark}`, the row "
                        "would agree over a branch the corpus never reaches")
    if not findings:
        print(f"split coverage: {len(scenarios)} crash cuts of "
              f"{len(_SPLIT_STEPS)}^1..{_SPLIT_DEPTH} bodies, {len(want)} "
              "reference behaviours, every cut inside the window leaving the "
              "mutated referent in the world")
    return findings


#: What the REFERENCE computed for each reconstructed statement, for the G6
#: non-vacuity ratchet: (confined, head count, leaked-root count). Filled by
#: `reference_from_tsv`; read by `confinement_coverage`. Kept beside the
#: compared verdict rather than inside it because these are evidence the row
#: BITES, not a claim either side makes.
_CONFINEMENTS: dict = {}


def confinement_coverage() -> list[str]:
    """The non-vacuity ratchet for the `C` row (G6, issue 276).

    Same discipline as `attenuation_coverage`, and for the same reason: the
    whole point of #276 is that a confinement row every admitted component
    satisfies trivially certifies nothing. Every exported `I` row IS from an
    admitted component, so if the row only ever said `ok` it would agree
    vacuously. So this states, and enforces, that the corpus actually
    EXERCISES both verdicts on the REFERENCE's own computation:

      * some statement is confined with a NON-EMPTY reach surface -- an `ok`
        that is a real confinement (every crossing declared), not the empty
        statement's free pass;
      * some statement LEAKS -- a head whose root is outside the component's
        declared context, which the row scores `fail`. This is the caught
        violation #276 requires: without one, `confinedB` would be a constant
        `true` over the corpus and the differential would prove nothing.

    A leaking statement is a `fail` on BOTH sides (both read head-roots against
    the same declared context), so the row bites without an admitted violation
    to point at -- the checker refuses those at parse (the G6 fixtures), so
    none reaches an `I` row. The bite is instead that the verdict is
    mutation-sensitive: `RevL.G6.g6_row_not_vacuous` proves the check flips
    when a leaking head is accepted, so a reference that drifted to accept one
    would diverge from the Lean row here.

    Returns findings, which the caller treats as gate failures.
    """
    confined_witness = leak_witness = None
    caught = 0
    for key, (confined, n_heads, n_leaked) in _CONFINEMENTS.items():
        if confined and n_heads > 0:
            confined_witness = confined_witness or key
        if not confined:
            caught += 1
            leak_witness = leak_witness or key
    findings: list[str] = []
    for label, witness in (
            ("a statement confined over a non-empty reach surface",
             confined_witness),
            ("a statement whose head leaks outside the declared context",
             leak_witness)):
        if witness is None:
            findings.append(f"confinement coverage: NO witness of {label} — "
                            "the C row would agree vacuously")
    if not findings:
        print(f"confinement coverage: {len(_CONFINEMENTS)} statements, "
              f"{caught} caught violations; confined={confined_witness} "
              f"leak={leak_witness}")
    return findings


#: non-vacuity ratchet for the S8/U5 rows (G8/G5, issue 276). Filled by
#: `reference_from_tsv`, read by `prog_coverage`. `_G8_SURFACES` is
#: `key -> caps tuple` for every compared (non-`n/a`) surface; `_G5_REGS` is
#: `key -> crossing count` for every compared (non-`n/a`) teardown.
_G8_SURFACES: dict = {}
_G5_REGS: dict = {}


def prog_coverage() -> list[str]:
    """The non-vacuity ratchet for the `S8`/`U5` rows (G8/G5, issue 276).

    Same discipline as `confinement_coverage`: a surface row that is empty on
    every statement, or a teardown row that is `0` on every effect, certifies
    nothing. The differential is model-vs-model (the Lean fold vs the Python
    fold over one `Prog`), so it agrees vacuously unless the corpus EXERCISES
    both classes of each verdict:

      * G8: some statement has a NON-EMPTY boundary surface (a crossing the
        reach fold actually enumerates) AND some statement has an empty one;
      * G5: some effect's teardown registers ZERO crossings (a clean inverse)
        AND some registers a POSITIVE count — the caught violation. That
        second witness cannot come from an admitted file (an admitted
        witnessed inverse registers nothing, by G5), so it comes from a
        refused fixture that still parses and exports rows
        (`examples/rejections/g5_undo_fn_emission.rvl`).

    The Lean side's `g5_row_not_vacuous` / `g8_row_not_vacuous` prove the same
    verdicts are mutation-sensitive, so a reference that drifted would diverge
    from the oracle here. Returns findings, treated as gate failures."""
    surf_nonempty = surf_empty = None
    for key, caps in _G8_SURFACES.items():
        if caps:
            surf_nonempty = surf_nonempty or key
        else:
            surf_empty = surf_empty or key
    reg_zero = reg_pos = None
    caught = 0
    for key, n in _G5_REGS.items():
        if n == 0:
            reg_zero = reg_zero or key
        elif n > 0:
            caught += 1
            reg_pos = reg_pos or key
    findings: list[str] = []
    for label, witness in (
            ("a statement with a non-empty G8 boundary surface", surf_nonempty),
            ("a statement with an empty G8 boundary surface", surf_empty),
            ("an effect whose teardown registers no crossings", reg_zero),
            ("an effect whose teardown registers a crossing (caught G5 "
             "violation)", reg_pos)):
        if witness is None:
            findings.append(f"prog coverage: NO witness of {label} — "
                            "the S8/U5 rows would agree vacuously")
    if not findings:
        print(f"prog coverage: {len(_G8_SURFACES)} surfaces, "
              f"{len(_G5_REGS)} teardowns, {caught} caught G5 violations; "
              f"surface={surf_nonempty} teardown_pos={reg_pos}")
    return findings


#: non-vacuity ratchet for the A2 row (issue 1166). Filled by
#: `reference_from_tsv`, read by `a2_coverage`: `(file, comp) ->
#: (admitted, acquisitions, provisions)` for every component's body.
_A2_BODIES: dict = {}


def a2_coverage() -> list[str]:
    """The non-vacuity ratchet for the `A2` row (issue 1166).

    Same discipline as the ratchets above: a row that says `ok` over bodies
    with no provision, or no acquisition, certifies nothing about the
    ordering — the fold's flag is never set, or never tested. So the corpus
    must EXERCISE the rule on the reference's own fold:

      * some body is ADMITTED with at least one provision AND at least one
        acquisition — the ordinary `let x = effect … undo …; provide k { … }`
        shape, where the flag is set and every acquisition sits above it;
      * some body is REFUSED — an acquisition after the first `provide`
        (`examples/rejections/a2_acquire_after_provide.rvl`).

    A refused body is a `fail` on both sides (the oracle's `a2OKB` and this
    fold are the same rule), so the row bites through
    `RevL.A2.a2_not_vacuous` / `RevL.A2.fixture_refused`: the verdict flips
    between the two shapes, and a reference that drifted to accept the
    second would diverge from the Lean row here. Returns findings, treated
    as gate failures."""
    admitted = refused = None
    for key, (ok, n_acq, n_prov) in _A2_BODIES.items():
        if ok and n_acq > 0 and n_prov > 0:
            admitted = admitted or key
        if not ok:
            refused = refused or key
    findings: list[str] = []
    for label, witness in (
            ("an admitted body with both a provision and an acquisition",
             admitted),
            ("a body refused for an acquisition after a provision", refused)):
        if witness is None:
            findings.append(f"a2 coverage: NO witness of {label} — "
                            "the A2 row would agree vacuously")
    if not findings:
        print(f"a2 coverage: {len(_A2_BODIES)} bodies; "
              f"admitted={admitted} refused={refused}")
    return findings


#: What the REFERENCE computed for each DF row: (admitted, the file's
#: (scope, position) reaches). Filled by `reference_from_tsv`; read by
#: `deferred_coverage`.
_DEFERRED_FILES: dict = {}

#: What the REFERENCE decided for each file carrying a `GAP` site: (admitted,
#: the site classes). Filled by `reference_from_tsv`, read by
#: `acquire_position_coverage`.
_ACQUIRE_POSITION_FILES: dict = {}


def acquire_position_coverage() -> list[str]:
    """The non-vacuity ratchet for the `GAQ` row (issue #3838).

    A row that said `ok` over files with no bind site in a provide-method
    body would agree over nothing. The corpus must EXERCISE the rule on both
    sides of it:

      * a file ADMITTED with at least one site (`spawn`, `witnessed` and
        `host-result` sites all appear where the checker admits);
      * a file REFUSED for an `other` site (the issue-#3838 fixture's
        `acquire` extern bind).

    The verdict is the model's `RevL.G4AcquirePosition.acquirePositionB` on
    the Lean side, so a reference that drifted to admit an `other` site
    diverges from the Lean row. Returns findings, treated as gate failures.
    """
    witnesses = {
        "an admitted file with a bind site in a provide-method body":
            lambda ok, classes: ok and bool(classes),
        "an admitted file with a `spawn` site":
            lambda ok, classes: ok and "spawn" in classes,
        "an admitted file with a `witnessed` site":
            lambda ok, classes: ok and "witnessed" in classes,
        "an admitted file with a `host-result` site":
            lambda ok, classes: ok and "host-result" in classes,
        "a file refused for an `other` site":
            lambda ok, classes: not ok and "other" in classes,
    }
    findings: list[str] = []
    found: dict[str, str] = {}
    for label, test in witnesses.items():
        hit = next((rel for rel, (ok, classes)
                    in sorted(_ACQUIRE_POSITION_FILES.items())
                    if test(ok, classes)), None)
        if hit is None:
            findings.append(f"acquire position coverage: NO witness of "
                            f"{label}: the GAQ row would agree vacuously")
        else:
            found[label] = hit
    if not findings:
        sites = sum(1 for _ok, classes in _ACQUIRE_POSITION_FILES.values()
                    if classes)
        print(f"acquire position coverage: "
              f"{len(_ACQUIRE_POSITION_FILES)} files, {sites} carry a site; "
              f"witnesses " + ", ".join(sorted(set(found.values()))))
    return findings


def deferred_coverage() -> list[str]:
    """The non-vacuity ratchet for the `DF` row (issue #1742).

    A row that said `ok` over files with no `deferred` extern would agree
    over nothing. The corpus must EXERCISE the rule on both sides of it:

      * a file ADMITTED with at least one reach (`ok_emit_step.rvl`: the
        extern called in a component);
      * a file REFUSED for a call in a `fn` or `test` body
        (`g4_call_in_fn_body.rvl`), one for a call inside an arrow there
        (`g4_call_in_arrow_in_fn_body.rvl`), and one for a value reference
        in a component (`g4_value_in_component.rvl`).

    The verdict is the model's `RevL.G4Deferred.deferredB` on the Lean side,
    so a reference that drifted to admit one of those shapes diverges from
    the Lean row. Returns findings, treated as gate failures."""
    witnesses = {
        "an admitted file that reaches a deferred extern":
            lambda ok, reach: ok and bool(reach),
        "a file refused for a call in a fn or test body":
            lambda ok, reach: not ok and any(
                sc in ("fn", "test") and pos == "call" for sc, pos in reach),
        "a file refused for a call inside an arrow in a fn or test body":
            lambda ok, reach: not ok and any(
                sc in ("fn", "test") and pos == "arrow" for sc, pos in reach),
        "a file refused for a value reference in a component":
            lambda ok, reach: not ok and ("component", "value") in reach,
    }
    findings: list[str] = []
    found: dict[str, str] = {}
    for label, test in witnesses.items():
        hit = next((rel for rel, (ok, reach) in sorted(_DEFERRED_FILES.items())
                    if test(ok, reach)), None)
        if hit is None:
            findings.append(f"deferred coverage: NO witness of {label} — "
                            "the DF row would agree vacuously")
        else:
            found[label] = hit
    if not findings:
        reaching = sum(1 for _ok, reach in _DEFERRED_FILES.values() if reach)
        print(f"deferred coverage: {len(_DEFERRED_FILES)} files, {reaching} "
              f"reach a deferred extern; witnesses "
              + ", ".join(sorted(set(found.values()))))
    return findings


#: What the REFERENCE decided per file under the EV row: (admitted, the set of
#: (scope, position) reaches). Filled by `reference_from_tsv`, read by
#: `emission_value_coverage`.
_EMISSION_VALUE_FILES: dict = {}


def emission_value_coverage() -> list[str]:
    """The non-vacuity ratchet for the `EV` row (issues #2842 and #2834).

    The corpus must exercise the rule on both sides of it
    (tests/fixtures/emission_value/): a file ADMITTED with a reach, and files
    REFUSED for a value in a component, for a value in a `fn` body, and for
    a call inside an arrow in a `fn` body. The verdict is the model's
    `RevL.G4EmissionValue.emissionValueB` on the Lean side. Returns findings,
    treated as gate failures."""
    witnesses = {
        "an admitted file that reaches an emission":
            lambda ok, reach: ok and bool(reach),
        "a file refused for a value reference in a component":
            lambda ok, reach: not ok and ("component", "value") in reach,
        "a file refused for a value reference in a fn body":
            lambda ok, reach: not ok and ("fn", "value") in reach,
        "a file refused for a call inside an arrow in a fn body":
            lambda ok, reach: not ok and ("fn", "arrow") in reach,
    }
    findings: list[str] = []
    found: dict[str, str] = {}
    for label, test in witnesses.items():
        hit = next((rel for rel, (ok, reach)
                    in sorted(_EMISSION_VALUE_FILES.items())
                    if test(ok, reach)), None)
        if hit is None:
            findings.append(f"emission value coverage: NO witness of {label}: "
                            "the EV row would agree vacuously")
        else:
            found[label] = hit
    if not findings:
        reaching = sum(1 for _ok, reach in _EMISSION_VALUE_FILES.values()
                       if reach)
        print(f"emission value coverage: {len(_EMISSION_VALUE_FILES)} files, "
              f"{reaching} reach an emission; witnesses "
              + ", ".join(sorted(set(found.values()))))
    return findings


#: What the REFERENCE decided for each marked crossing under the approval
#: floor: (admitted, carries an edge, reaches an approval-required token).
#: Filled by `reference_from_tsv`, read by `approval_coverage`.
_APPROVAL_ROWS: dict = {}


def approval_coverage() -> list[str]:
    """The non-vacuity ratchet for the `AP` row (issue #1455).

    Every approval refusal in the corpus is a crossing with NO edge, and a
    row that only ever refused edgeless crossings could not tell the floor
    from "an approval-required token is never crossed". So the corpus must
    exercise the edge on the reference's own coverage test:

      * a crossing ADMITTED because its edge covers the approval-required
        token it reaches (the head of
        `examples/rejections/g4_approval_compensate_other_edge.rvl`);
      * a crossing REFUSED although it carries an edge, because the edge's
        scope does not reach the token (that file's compensation);
      * a crossing REFUSED with no edge at all (the value form, and every
        other approval fixture);
      * a crossing ADMITTED with no edge because it reaches no
        approval-required token (the head of
        `examples/rejections/g4_approval_compensate.rvl`): the floor is keyed
        by token, not by the file.

    Returns findings, treated as gate failures."""
    witnesses = {"covered": None, "other-edge": None, "no-edge": None,
                 "unrequired": None}
    for key, (ok, has_edge, needed) in sorted(_APPROVAL_ROWS.items()):
        if ok and has_edge and needed:
            witnesses["covered"] = witnesses["covered"] or key
        if not ok and has_edge:
            witnesses["other-edge"] = witnesses["other-edge"] or key
        if not ok and not has_edge:
            witnesses["no-edge"] = witnesses["no-edge"] or key
        if ok and not needed:
            witnesses["unrequired"] = witnesses["unrequired"] or key
    labels = {
        "covered": "a crossing admitted because its edge covers the token",
        "other-edge": "a crossing refused under an edge that does not cover it",
        "no-edge": "a crossing refused for carrying no edge",
        "unrequired": "a crossing admitted with no edge, reaching no "
                      "approval-required token",
    }
    findings = [f"approval coverage: NO witness of {labels[k]} — the AP row "
                "would agree vacuously" for k, w in witnesses.items() if w is None]
    if not findings:
        print(f"approval coverage: {len(_APPROVAL_ROWS)} crossings; "
              + " ".join(f"{k}={w}" for k, w in witnesses.items()))
    return findings


#: What the REFERENCE decided for each model placement and reach edge:
#: `("place", file, comp) -> (admitted, routes a confidentiality origin)`,
#: `("reach", file, comp, role) -> (admitted, True)`.
_MODEL_ROWS: dict = {}


def model_coverage() -> list[str]:
    """The non-vacuity ratchet for the `MPV` and `MAV` rows (issue #1811):
    a confidentiality origin placed on the device and one placed off it, and
    a consulted role whose reach the component covers and one it does not.
    Returns findings, treated as gate failures."""
    def hit(kind: str, ok: bool, need_conf: bool = False) -> bool:
        return any(k[0] == kind and v[0] is ok and (v[1] or not need_conf)
                   for k, v in _MODEL_ROWS.items())

    witnesses = {
        "an admitted confidential placement": hit("place", True, True),
        "a refused off-device placement": hit("place", False, True),
        "an admitted model reach": hit("reach", True),
        "a refused model reach": hit("reach", False),
    }
    findings = [f"model coverage: NO witness of {k} — the row would agree "
                "vacuously" for k, ok in witnesses.items() if not ok]
    if not findings:
        print(f"model coverage: {len(_MODEL_ROWS)} placements and reach "
              "edges, each admitted and refused")
    return findings


#: What the REFERENCE decided for each council's tie policy (issue #1811):
#: `(file, council) -> admitted`. Read by `council_coverage`.
_COUNCIL_ROWS: dict = {}


def council_coverage() -> list[str]:
    """The non-vacuity ratchet for the `CTV` row (issue #1811): a tie policy
    the row admits and one it refuses, so the printed verdict is
    mutation-sensitive rather than uniformly `ok`. Returns findings, treated
    as gate failures."""
    witnesses = {
        "an admitted tie policy": any(_COUNCIL_ROWS.values()),
        "a refused tie policy": any(not v for v in _COUNCIL_ROWS.values()),
    }
    findings = [f"council coverage: NO witness of {k} — the row would agree "
                "vacuously" for k, ok in witnesses.items() if not ok]
    if not findings:
        print(f"council coverage: {len(_COUNCIL_ROWS)} council tie policies, "
              "both admitted and refused")
    return findings


#: What the REFERENCE decided for each `TAINT` row (issue #1811 group 2):
#: `file -> (sink class, label, admitted, walk, hops)`. Read by `g9_coverage`.
_G9_ROWS: dict = {}


def g9_coverage() -> list[str]:
    """The non-vacuity ratchet for the `TAINT` row (issue #1811 group 2).

    THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK — and this ratchet can
    only enforce the first half. Every taint refusal in the corpus IS a
    refusal, so a ratchet shaped like `council_coverage`'s (one row admitted
    and one refused) could never be satisfied: an admitted corpus row is a
    `missed-G9`, which is fatal. What is enforced instead is that the rule
    BITES on every row: the label the checker reported must be non-empty, and
    the verdict must FLIP when it is emptied — the shape
    `RevL.G9Flow.escapeFlow` reaches once the declassification the checker's
    own refusal names has been applied. A rule that returned a constant, or a
    row whose walk is clean to begin with, fails that.

    The other half, that the checker's walk COVERS every tainting path, is
    NOT roadmap item 418 step 9 — that step's "after an operational semantics
    exists" is the precondition for stating the obligation, not the
    obligation. It is issue #2108, and it is discharged by the
    `GB`/`GP`/`GW`/`GC` rows and `RevL.G9Coverage`, not by this rule row.
    in this row. Returns findings, treated as gate failures."""
    findings = [f"g9 coverage: {rel}: {why}"
                for rel, why in sorted(_G9_UNREADABLE.items())]
    if not _G9_ROWS:
        findings.append("g9 coverage: no TAINT rows at all — the row would "
                        "decide nothing and agree vacuously")
        return findings
    for rel, (cls, label, admits, walk, hops) in sorted(_G9_ROWS.items()):
        if _g9_admits(cls, []) == admits:
            findings.append(
                f"g9 coverage: {rel}: the row decides "
                f"{'admitted' if admits else 'refused'} both at the reported "
                f"label {','.join(label) or '(empty)'} and with that label "
                "emptied — the verdict does not read the label")
        if not label:
            findings.append(f"g9 coverage: {rel}: the reported label is "
                            "empty, so the row is deciding a clean walk")
        if not walk:
            findings.append(f"g9 coverage: {rel}: the row reports no walk")
        elif str(walk.count(G9_STEP_SEP)) != hops:
            findings.append(
                f"g9 coverage: {rel}: the row reports {hops} hops over the "
                f"{walk.count(G9_STEP_SEP)}-hop walk {walk!r}")
    if not findings:
        print(f"g9 coverage: {len(_G9_ROWS)} TAINT rows over "
              f"classes={','.join(sorted({c for c, *_ in _G9_ROWS.values()}))}, "
              "each flipping when its label is emptied — the rule ON THE "
              "CORPUS (the walk the checker DISCOVERED), NOT coverage of the "
              "checker's walk")
    return findings


#: What the REFERENCE decided for each `RETAIN` row (issue #1811 group 3):
#: `file -> (scope, sink, policy, until, now, chain, hops, holds)`. Read by
#: `retain_coverage`.
_GRETAIN_ROWS: dict = {}

#: One year, in the whole seconds the row carries. `retain_coverage` moves an
#: instant by this to prove the row reads it.
_YEAR_S = 365 * 24 * 60 * 60


def retain_coverage() -> list[str]:
    """The non-vacuity ratchet for the `RETAIN` row (issue #1811 group 3).

    THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK — and this ratchet can
    only enforce the first half. Every retention refusal in the corpus IS a
    refusal, so a ratchet shaped like `council_coverage`'s (one row admitted
    and one refused) could never be satisfied: an admitted corpus row is a
    `missed-G-RETAIN`, which is fatal. What is enforced instead is that the
    rule BITES on every row, on the one input the row carries that the file's
    TEXT does not fix — the instant:

      * the instant the checker REPORTED must be the instant this module
        pinned, so a pin that stopped taking effect is a finding and not a
        silent change of verdict;
      * the verdict must FLIP when that instant moves: `fail` past the
        deadline, `ok` AT the deadline and `ok` a year before it. `ok` at the
        deadline is the boundary the checker's own strict `as_of > until`
        draws, so a row that flipped a second either side of it would be
        deciding a rule the checker does not have.

    A rule that returned a constant, or a row whose deadline had not passed,
    fails both. The other half, that the checker's walk COVERS every retained
    path, is still unclaimed and is NOT roadmap item 418 step 9 — that step's
    "after an operational semantics exists" is the precondition. Issue #2108
    discharged it for the G9 walk alone. It is deliberately not claimed here or
    anywhere in this row. Returns findings, treated as gate failures."""
    findings = [f"retain coverage: {rel}: {why}"
                for rel, why in sorted(_GRETAIN_UNREADABLE.items())]
    if not _GRETAIN_ROWS:
        findings.append("retain coverage: no RETAIN rows at all — the row "
                        "would decide nothing and agree vacuously")
        return findings
    pinned = _gretain_epoch(RETENTION_AS_OF)
    for rel, (scope, sink, policy, until, now, chain, hops,
              holds) in sorted(_GRETAIN_ROWS.items()):
        if now != pinned:
            findings.append(
                f"retain coverage: {rel}: the checker evaluated at {now} but "
                f"this harness pinned {pinned} ({RETENTION_AS_OF}) — the row "
                "is deciding a verdict the wall clock chose")
        if not policy:
            findings.append(f"retain coverage: {rel}: the row names no policy")
        if not sink:
            findings.append(f"retain coverage: {rel}: the row names no sink")
        if not chain:
            findings.append(f"retain coverage: {rel}: the row reports no walk")
        elif str(chain.count(GRETAIN_STEP_SEP)) != hops:
            findings.append(
                f"retain coverage: {rel}: the row reports {hops} hops over the "
                f"{chain.count(GRETAIN_STEP_SEP)}-hop walk {chain!r}")
        at_deadline = _gretain_holds(scope, sink, chain, until, until)
        before = _gretain_holds(scope, sink, chain, until, until - _YEAR_S)
        after = _gretain_holds(scope, sink, chain, until, until + 1)
        if holds != after:
            findings.append(
                f"retain coverage: {rel}: the reference decided "
                f"{'holds' if holds else 'violated'} at the reported instant "
                f"but {'holds' if after else 'violated'} one second past the "
                "deadline")
        if not (not holds and at_deadline and before):
            findings.append(
                f"retain coverage: {rel}: the verdict does not read the "
                f"instant — past the deadline {holds}, at it {at_deadline}, "
                f"a year before it {before}")
    if not findings:
        print(f"retain coverage: {len(_GRETAIN_ROWS)} RETAIN rows over "
              f"scopes={','.join(sorted({s for s, *_ in _GRETAIN_ROWS.values()}))} "
              f"at the pinned instant {RETENTION_AS_OF}, each flipping when "
              "the instant moves past the deadline — the rule ON THE CORPUS "
              "(the sink and walk the checker DISCOVERED), NOT coverage of "
              "the checker's walk")
    return findings


#: What the REFERENCE read for each `INV` row (issue #2097):
#: `file -> (arm, acq, verb, inv, site, holds)`. Read by `g4inverse_coverage`.
_G4INV_ROWS: dict = {}


def _g4inv_required(arm: str, acq: str, verb: str) -> str | None:
    """`RevL.G4Inverse.requiredInverse`, respelled in Python so the reference's
    verdict is an INDEPENDENT recomputation: changing the model alone surfaces
    as a mismatch. The host arm reads the family's release, the write arm the
    write's table entry, and the extern arm IS the verb the checker's advice
    named — the declaration is the only fact that arm has."""
    if arm == "host":
        return G4INV_HOST_RELEASE.get(acq)
    if arm == "write":
        return G4INV_WRITE_INVERSE.get(acq)
    if arm == "extern":
        return verb
    return None


def _g4inverse_holds(arm: str, acq: str, verb: str, inv: str,
                     site: str) -> bool:
    """`RevL.G4Inverse.rowB` at the exported columns, respelled. The rule HOLDS
    when the acquisition's OWN inverse is the verb the checker demanded AND the
    site's `undo` is the spelling the checker demanded — spelling equality is
    what carries the receiver and the key."""
    required = _g4inv_required(arm, acq, verb)
    return required is not None and required == verb and site == inv


def g4inverse_coverage() -> list[str]:
    """The non-vacuity ratchet for the `INV` row (issue #2097).

    THE RULE ON THE CORPUS, NOT COVERAGE OF THE WALK — and this ratchet can
    only enforce the first half. Every `G4`/`inverse` refusal in the corpus IS
    a refusal, so a ratchet shaped like `council_coverage`'s (one row admitted
    and one refused) could never be satisfied: an admitted corpus row is a
    `missed-G4`, which is fatal. What is enforced instead is that the rule
    BITES on every row, on the one input the file's TEXT does not fix — the
    site:

      * the refusal must be one of the three sentences the row carries, and the
        acquisition it names must be one the row's tables hold, so a refusal
        that fell outside the row is a finding and not a silent `fail`;
      * the demanded verb must be the one the acquisition's OWN table holds, so
        a checker that began demanding a verb the row does not carry says so
        here rather than agreeing with itself;
      * the verdict must FLIP when the `site` column is replaced by the
        spelling the checker's own advice demanded: refused at the site the
        checker reported, admitted at the demanded spelling. A row that
        returned a constant, or that ignored the receiver or the key, fails
        this.

    A rule that returned a constant fails all three. The other half, that the
    checker's walk COVERS every bracket, is NOT roadmap item 418 step 9 — that
    step's "after an operational semantics exists" is the precondition for
    stating the obligation. Issue #2108 discharged it for the G9 walk alone,
    and this one is
    deliberately not claimed here or anywhere in this row. Returns findings,
    treated as gate failures."""
    findings = [f"g4inverse coverage: {rel}: {why}"
                for rel, why in sorted(_G4INV_UNREADABLE.items())]
    if not _G4INV_ROWS:
        findings.append("g4inverse coverage: no INV rows at all — the row "
                        "would decide nothing and agree vacuously")
        return findings
    for rel, (arm, acq, verb, inv, site, holds) in sorted(_G4INV_ROWS.items()):
        if arm not in G4INV_ARMS:
            findings.append(f"g4inverse coverage: {rel}: the row carries arm "
                            f"{arm!r}, which the rule does not state")
            continue
        required = _g4inv_required(arm, acq, verb)
        if required is None:
            findings.append(
                f"g4inverse coverage: {rel}: the {arm} arm names the "
                f"acquisition {acq!r}, which the row's table does not hold")
            continue
        if required != verb:
            findings.append(
                f"g4inverse coverage: {rel}: the checker demanded the verb "
                f"{verb!r} for {acq!r} but the row's own table holds "
                f"{required!r} — the model is behind the checker")
        if not inv:
            findings.append(f"g4inverse coverage: {rel}: the row carries no "
                            "demanded spelling to flip on")
            continue
        if not site:
            findings.append(f"g4inverse coverage: {rel}: the row carries no "
                            "site to decide")
            continue
        at_site = _g4inverse_holds(arm, acq, verb, inv, site)
        at_demand = _g4inverse_holds(arm, acq, verb, inv, inv)
        if holds != at_site:
            findings.append(
                f"g4inverse coverage: {rel}: the reference decided "
                f"{'holds' if holds else 'violated'} at the reported site but "
                f"{'holds' if at_site else 'violated'} at it")
        if at_site or not at_demand:
            findings.append(
                f"g4inverse coverage: {rel}: the verdict does not read the "
                f"site — at the reported {site!r} {at_site}, at the demanded "
                f"{inv!r} {at_demand}; the rule must be VIOLATED at the one "
                "and HOLD at the other")
    if not findings:
        print(f"g4inverse coverage: {len(_G4INV_ROWS)} INV rows over "
              f"arms={','.join(sorted({a for a, *_ in _G4INV_ROWS.values()}))} "
              "and acquisitions="
              f"{','.join(sorted({a for _arm, a, *_ in _G4INV_ROWS.values()}))}"
              ", each VIOLATED at the site the checker reported and HOLDING at "
              "the spelling it demanded — the rule ON THE CORPUS (the site the "
              "checker DISCOVERED), NOT coverage of the checker's walk")
    return findings


#: What the REFERENCE read for each component's declaration rules: (steps,
#: intercept targets, provides, operations). Read by `prelude_coverage`.
_PRELUDE_ROWS: dict = {}


def prelude_coverage(ref) -> list[str]:
    """The non-vacuity ratchet for the `PL`, `IC` and `MS` rows (issue
    #1809). Each must be exercised on both sides: a prelude before an action
    admitted and one after refused; an intercept of a requirement admitted
    and one of a provision refused; a declared operation admitted and an
    undeclared one refused. Returns findings, treated as gate failures."""
    def find(rows: dict, want: str, test) -> object:
        return next((k for k in sorted(rows) if rows[k] == want
                     and test(_PRELUDE_ROWS.get(k))), None)

    has_steps = lambda x: x is not None and "prelude" in x[0] and "action" in x[0]  # noqa: E731
    has_targets = lambda x: x is not None and bool(x[1])  # noqa: E731
    has_calls = lambda x: x is not None and bool(x[3])  # noqa: E731
    witnesses = {
        "an admitted prelude before an action": find(ref.preludes, "ok", has_steps),
        "a refused prelude after an action": find(ref.preludes, "fail", has_steps),
        "an admitted intercept of a requirement": find(ref.intercepts, "ok", has_targets),
        "a refused intercept of a provision": find(ref.intercepts, "fail", has_targets),
        "an admitted declared operation": find(ref.methods, "ok", has_calls),
        "a refused undeclared operation": find(ref.methods, "fail", has_calls),
    }
    findings = [f"declaration-rule coverage: NO witness of {k} — the row would "
                "agree vacuously" for k, w in witnesses.items() if w is None]
    if not findings:
        print(f"declaration-rule coverage: {len(_PRELUDE_ROWS)} components, "
              "each rule admitted and refused at least once")
    return findings


#: What the REFERENCE decided for each A1 site: (admitted, kind, reaches).
#: Filled by `reference_from_tsv`, read by `async_coverage`.
_ASYNC_ROWS: dict = {}


def async_coverage() -> list[str]:
    """The non-vacuity ratchet for the `A1` row (issue #1808).

    For each rule the corpus must carry the admitted shape and the refused
    one: an awaited step that reaches async and one that does not, an
    unawaited step that reaches nothing and one that reaches async, a sync
    method that reaches nothing and one that reaches async, and a teardown
    slot that reaches nothing and one that suspends.

    Returns findings, treated as gate failures."""
    groups = {"awaited": ("effectAwait", "emitAwait"),
              "unawaited": ("effect", "emit"),
              "sync method": ("syncMethod",),
              "teardown": ("undo", "compensate")}
    findings: list[str] = []
    seen: dict[str, str] = {}
    for label, kinds in groups.items():
        for want in (True, False):
            hit = next((k for k, (ok, kind, _r) in sorted(_ASYNC_ROWS.items())
                        if kind in kinds and ok is want), None)
            name = f"{'an admitted' if want else 'a refused'} {label} site"
            if hit is None:
                findings.append(f"async coverage: NO witness of {name} — the "
                                "A1 row would agree vacuously")
            else:
                seen[name] = hit[0]
    if not findings:
        print(f"async coverage: {len(_ASYNC_ROWS)} sites, every rule admitted "
              "and refused at least once")
    return findings


#: What the REFERENCE decided for each component's access: (admitted, the
#: classes its roots fell in). Filled by `reference_from_tsv`, read by
#: `access_coverage`.
_ACCESS_ROWS: dict = {}

#: The facts each component's classification was made from, as
#: `(file, comp) -> (declared, [(scope, bound names, {root: file kind})])`.
#: Filled by `reference_from_tsv`, read by `access_coverage`, which re-decides
#: the component with its bindings POOLED to show the per-scope reading bites.
_ACCESS_FACTS: dict = {}

#: The verdict's own class of every root, as `(file, comp, scope, root) ->
#: class`. Filled by `reference_from_tsv`, read by `access_coverage`'s
#: separate-scopes witness.
_ACCESS_ROOT_CLASSES: dict = {}


def _g1_classify(declared: set, bound: set, kind: str, root: str) -> str:
    """`RevL.G1Access.classify` respelled in Python, so the reference's
    classification is an INDEPENDENT recomputation of the model's: a binding of
    the scope shadows what the file resolves, an `intercept` target (`key`) is
    never shadowed, and a root nothing else resolves is a declared requirement
    or is undeclared."""
    if kind == "key":
        return "declared" if root in declared else "undeclared"
    if root in bound:
        return "bound"
    if kind in ("callable", "imported", "host", "ctor"):
        return kind
    return "declared" if root in declared else "undeclared"


def _g1_event_class(declared: set, kind: str, root: str, in_view: bool) -> str:
    """The class of ONE use event (block scope, issue #3838): an `intercept`
    target (`key`) is never shadowed, a root in view at its use site is
    `bound`, and anything else falls through to what the file resolves it to
    or to the declared requirements, as `_g1_classify` does. This is
    `RevL.G1Access.eventClass` respelled in Python."""
    if kind == "key":
        return "declared" if root in declared else "undeclared"
    if in_view:
        return "bound"
    if kind in ("callable", "imported", "host", "ctor"):
        return kind
    return "declared" if root in declared else "undeclared"


def _g1_scope_classes(declared: set, uses: dict[str, str],
                      events: list[tuple[int, str, str]]) -> dict[str, str]:
    """Fold one scope's GEV event stream into the class of each root it uses
    (block scope, issue #3838). The fold is the checker's name resolution:
    `enter` opens a block, `leave` closes it, `bind` adds a name to the top
    block, and a `use` is in view when its root sits in some block of the
    stack at that point. A root is `undeclared` when any of its uses
    classifies so, `bound` when any use is in view, and otherwise carries the
    fall-through class its file kind and the declared requirements give it.
    This is `RevL.G1Access.scopeEventsB` respelled in Python."""
    stack: list[set[str]] = [set()]
    views: dict[str, list[bool]] = {}
    for _ord, kind, name in events:
        if kind == "enter":
            stack.append(set())
        elif kind == "leave":
            if len(stack) > 1:
                stack.pop()
        elif kind == "bind":
            stack[-1].add(name)
        elif kind == "use":
            views.setdefault(name, []).append(
                any(name in block for block in stack))
    classes: dict[str, str] = {}
    for root, kind in uses.items():
        seen = {_g1_event_class(declared, kind, root, v)
                for v in views.get(root, [])}
        if not seen:
            seen = {_g1_event_class(declared, kind, root, False)}
        if "undeclared" in seen:
            classes[root] = "undeclared"
        elif "bound" in seen:
            classes[root] = "bound"
        else:
            classes[root] = sorted(seen)[0]
    return classes


def access_coverage() -> list[str]:
    """The non-vacuity ratchet for the `G1` row (issues #1807 and #2744).

    A row that only ever saw requirement roots could not tell the rule from
    "every head is a requirement", and a classification that was never moved
    off the component could not tell a per-scope reading from a pooled one.
    The corpus must carry:

      * a component REFUSED for an undeclared access root
        (`examples/rejections/g1_undeclared_access.rvl`);
      * an ADMITTED component with an access root that is declared;
      * an ADMITTED component whose roots include a binding of the scope, a
        module callable and a host family, so each exclusion is exercised
        where the checker admits;
      * a component REFUSED only because a name is bound in ANOTHER scope:
        re-deciding it with every scope's bindings pooled (the component-wide
        reading the first slice carried) ADMITS it, so the per-scope
        classification is shown to change a verdict, and
      * an ADMITTED component in which one name is `bound` in one scope and
        classifies differently in another, so the scopes' bindings are
        shown not to leak into each other where the checker admits.

    Returns findings, treated as gate failures."""
    witnesses = {"refused": None, "declared": None, "excluded": None,
                 "pooled": None, "separate": None}
    for key, (ok, classes) in sorted(_ACCESS_ROWS.items()):
        if not ok:
            witnesses["refused"] = witnesses["refused"] or key
        if ok and "declared" in classes:
            witnesses["declared"] = witnesses["declared"] or key
        if ok and {"bound", "callable", "host"} <= classes:
            witnesses["excluded"] = witnesses["excluded"] or key
        declared, scopes = _ACCESS_FACTS.get(key, (set(), []))
        pooled: set = set()
        for _scope, bound, _uses in scopes:
            pooled |= bound
        pooled_ok = all(_g1_classify(declared, pooled, kind, root) != "undeclared"
                        for _scope, _bound, uses in scopes
                        for root, kind in uses.items())
        if not ok and pooled_ok:
            witnesses["pooled"] = witnesses["pooled"] or key
        # the separate witness reads the VERDICT's own per-root classes (the
        # block-scope fold's output), not a flat re-decision over `GAL`:
        # since issue #3838 the verdict folds the GEV stream, and `GAL` carries
        # only the scope's top-level bindings
        classes_of: dict[str, set] = {}
        for (f, c, _s, root), cls in _ACCESS_ROOT_CLASSES.items():
            if (f, c) == key:
                classes_of.setdefault(root, set()).add(cls)
        if ok and any("bound" in c and len(c) > 1 for c in classes_of.values()):
            witnesses["separate"] = witnesses["separate"] or key
    labels = {"refused": "a component refused for an undeclared access root",
              "declared": "an admitted component with a declared access root",
              "excluded": "an admitted component using a binding of its scope, "
                          "a callable and a host family",
              "pooled": "a component refused only because a name is bound in "
                        "another scope, which pooled bindings would admit",
              "separate": "an admitted component in which one name is bound "
                          "in one scope and classifies differently in another"}
    findings = [f"access coverage: NO witness of {labels[k]} — the G1 row "
                "would agree vacuously" for k, w in witnesses.items() if w is None]
    if not findings:
        print(f"access coverage: {len(_ACCESS_ROWS)} components; "
              + " ".join(f"{k}={w}" for k, w in witnesses.items()))
    return findings


#: What the REFERENCE decided for each binding scope: (admitted, binds,
#: opens a block). Filled by `reference_from_tsv`, read by `binding_coverage`.
_BINDING_ROWS: dict = {}


def binding_coverage() -> list[str]:
    """The non-vacuity ratchet for the `BU` row (issue #1812).

    A row that said `ok` over scopes that bind nothing, or never saw a block,
    would agree vacuously. The corpus must carry:

      * a scope REFUSED for a binding that reuses a name in view (the
        method of `examples/rejections/g6_method_local_shadows_component.rvl`);
      * an ADMITTED scope that binds a name and opens a block, so the block
        scoping is exercised on the admitted side.

    Returns findings, treated as gate failures."""
    witnesses = {"refused": None, "scoped": None}
    for key, (ok, binds, blocks) in sorted(_BINDING_ROWS.items()):
        if not ok:
            witnesses["refused"] = witnesses["refused"] or key
        if ok and binds and blocks:
            witnesses["scoped"] = witnesses["scoped"] or key
    labels = {"refused": "a scope refused for rebinding a name in view",
              "scoped": "an admitted scope that binds a name and opens a block"}
    findings = [f"binding coverage: NO witness of {labels[k]} — the BU row "
                "would agree vacuously" for k, w in witnesses.items() if w is None]
    if not findings:
        print(f"binding coverage: {len(_BINDING_ROWS)} scopes; "
              + " ".join(f"{k}={w}" for k, w in witnesses.items()))
    return findings


def run_oracle(tsv_path: Path, out_path: Path) -> str | None:
    """Run the Lean oracle over the corpus TSV; None if lake is absent."""
    if shutil.which("lake") is None:
        print("SKIP (loud): lake not on PATH — formal verdicts NOT computed")
        return None
    proc = subprocess.run(
        ["lake", "env", "lean", "--run", str(FORMAL / "harness" / "Oracle.lean"),
         str(tsv_path), str(out_path)],
        cwd=FORMAL, capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        print(proc.stdout[-2000:])
        print(proc.stderr[-2000:])
        raise SystemExit("differential oracle: Lean oracle failed")
    return out_path.read_text(encoding="utf-8")


class Verdicts(NamedTuple):
    """One side's verdicts. `files` are V rows (disjoint, closed, link),
    `comps` G rows, `providers` P rows, `spawns` W rows, `refused` X rows,
    `dispositions` D rows (G7 teardown: replayed / discharged / stranded),
    `recoveries` O rows (A8/R4 crash recovery: outcome / applied / residue /
    the roll-forward's flushed and owed emissions), `splits` SK rows (A8
    split-step crash cuts: outcome / applied / residue / the world recovery
    leaves, issue #2740),
    `confinements` C rows (G6: a reconstructed statement's reach surface is
    within its component's declared context), `g8surface` S8 rows (G8: a
    statement's boundary surface over the reconstructed `Prog`), `g5reg` U5
    rows (G5: an effect's teardown registration count), `a9` A9 rows (every
    installed provide block's key is declared in the `provides` clause, and
    every declared key is installed by a block or a `realms(...)` route),
    `configs` CD rows (G4 config-is-data: a config field's declared type is
    built out of data), `a2` A2 rows (A2: no acquisition after a provision in
    a component's activation body), `deferred` DF rows (G4 deferred position:
    a `deferred` emission is reached only by a call in a component),
    `approvals` AP rows (the G4 approval floor: every approval-required token
    a marked crossing reaches is covered by its `with` edge, issue #1455),
    `bindings` BU rows (G6 binding uniqueness: no binding reuses a name in
    view, issue #1812), `access` G1 rows (G1 declared access: every access
    root is a declared requirement, issue #1807), `async_sites` A1 rows and
    `async_sigs` A1S rows (A1 async colour, issue #1808), and `preludes`
    PL, `intercepts` IC and `methods` MS rows (prelude ordering, intercept
    target and method in service, issue #1809), `places` MPV and
    `model_reach` MAV rows (G-MODEL-PLACE, issue #1811), `councils` CTV rows
    (G-COUNCIL-SPLIT: no declared council admits when its members disagree,
    issue #1811), and `g9` TAINT rows (G9 / G-SECRET-FLOW: the rule at the
    sink class and label of the walk the checker DISCOVERED — the rule on the
    corpus, NOT coverage of the checker's walk, issue #1811 group 2), and
    `sw` SW rows (the witnessed-extern site-`undo` rule at the head
    classification and the site `undo` the export carries — the rule ON THE
    CORPUS, NOT coverage of the checker's site walk, issue #2098), and
    `a5` A5 rows (compensation accompanies an emission: a `compensatable`
    extern fills its `compensate` slot and a class with no inverse does not,
    at the declaration's own capability token — the rule ON THE CORPUS, read
    off the declaration the export carries and the refusal the checker
    REPORTS under `G4`/`reversibility`, issue #2114), and `gc` GC rows (G9
    coverage: the walk the checker PERFORMED visits every statement of the
    body the parse enumerates and seeds every origin-carrying parameter — the
    obligation `RevL.G9Coverage.coversBodyB` states, issue #2108), and `g1cov`
    G1C rows (G1 declared-access coverage: the lowering walk the checker
    PERFORMED visits as many statements of each scope as the body the parse
    enumerates declares, and seeds every declared parameter of each scope, the obligation
    `RevL.G1Coverage.coversAccessBodyB` states, issue #2744), and `ev`
    EV rows (G4 emission value: an emission is reached only by a call, never
    as a function value, issues #2842 and #2834), and `acquire_pos` GAQ rows
    (G4 acquire position: a let-effect bind inside a provide-method body
    acquires only `spawn`, a result-declared host verb or a `witnessed`
    extern, issue #3838)."""
    files: dict[str, tuple[str, str, str]]
    comps: dict[tuple[str, str], str]
    providers: dict[tuple[str, str, str, str, str], str]
    spawns: dict[tuple[str, str, str], str]
    refused: dict[str, str]
    dispositions: dict[str, tuple[tuple, tuple, tuple]]
    recoveries: dict[str, tuple]
    confinements: dict[tuple[str, str, str], str]
    g8surface: dict[tuple[str, str, str], object]
    g5reg: dict[tuple[str, str, str], object]
    a9: dict[tuple[str, str], str]

    configs: dict[tuple[str, str, str, str], str]
    a2: dict[tuple[str, str], str]
    deferred: dict[str, str]
    approvals: dict[tuple[str, str, str], str]
    bindings: dict[tuple[str, str, str], str]
    access: dict[tuple[str, str], str]
    async_sites: dict[tuple[str, str, str], str]
    async_sigs: dict[tuple[str, str, str], str]
    preludes: dict[tuple[str, str], str]
    intercepts: dict[tuple[str, str], str]
    methods: dict[tuple[str, str], str]
    places: dict[tuple[str, str], str]
    model_reach: dict[tuple[str, str, str], str]
    councils: dict[tuple[str, str], str]
    g9: dict[str, str]
    retain: dict[str, str]
    inv: dict[str, str]
    sw: dict[tuple[str, str, str], str]
    a5: dict[tuple[str, str, str], str]
    gc: dict[tuple[str, str, str], str]
    g1cov: dict[tuple[str, str, str], str]
    g1scope: dict[tuple[str, str, str], str]
    g1class: dict[tuple[str, str, str, str], str]
    ev: dict[str, str]
    ir_disjoint: dict[str, str]
    ir_kept: dict[str, str]
    splits: dict[str, tuple]
    cards: dict[tuple[str, str, str], str]
    acquire_pos: dict[str, str]

    def total(self) -> int:
        return (len(self.files) + len(self.comps) + len(self.providers)
                + len(self.spawns) + len(self.refused)
                + len(self.dispositions) + len(self.recoveries)
                + len(self.confinements) + len(self.g8surface)

                + len(self.g5reg) + len(self.a9) + len(self.configs)
                + len(self.a2) + len(self.deferred)
                + len(self.approvals) + len(self.bindings)
                + len(self.access) + len(self.async_sites)
                + len(self.async_sigs) + len(self.preludes)
                + len(self.intercepts) + len(self.methods)
                + len(self.places) + len(self.model_reach)
                + len(self.councils) + len(self.g9) + len(self.retain)
                + len(self.inv)
                + len(self.sw) + len(self.a5) + len(self.gc)
                + len(self.g1cov) + len(self.g1scope)
                + len(self.g1class)
                + len(self.ev) + len(self.ir_disjoint) + len(self.ir_kept) + len(self.splits)
                + len(self.cards) + len(self.acquire_pos))



def _cols(field: str) -> list[str]:
    """One `key=a,b,c` verdict column as a label list; empty for `key=`."""
    body = field.split("=", 1)[1]
    return [x for x in body.split(",") if x]


def parse_verdicts(text: str) -> Verdicts:
    """Parse oracle output into verdict maps."""
    files: dict[str, tuple[str, str, str]] = {}
    comps: dict[tuple[str, str], str] = {}
    providers: dict[tuple[str, str, str, str, str], str] = {}
    spawns: dict[tuple[str, str, str], str] = {}
    refused: dict[str, str] = {}
    dispositions: dict[str, tuple[tuple, tuple, tuple]] = {}
    recoveries: dict[str, tuple] = {}
    splits: dict[str, tuple] = {}
    confinements: dict[tuple[str, str, str], str] = {}
    g8surface: dict[tuple[str, str, str], object] = {}
    g5reg: dict[tuple[str, str, str], object] = {}
    a9: dict[tuple[str, str], str] = {}

    configs: dict[tuple[str, str, str, str], str] = {}
    a2: dict[tuple[str, str], str] = {}
    deferred: dict[str, str] = {}
    approvals: dict[tuple[str, str, str], str] = {}
    bindings: dict[tuple[str, str, str], str] = {}
    access: dict[tuple[str, str], str] = {}
    async_sites: dict[tuple[str, str, str], str] = {}
    async_sigs: dict[tuple[str, str, str], str] = {}
    preludes: dict[tuple[str, str], str] = {}
    intercepts: dict[tuple[str, str], str] = {}
    methods: dict[tuple[str, str], str] = {}
    places: dict[tuple[str, str], str] = {}
    model_reach: dict[tuple[str, str, str], str] = {}
    councils: dict[tuple[str, str], str] = {}
    g9: dict[str, str] = {}
    retain: dict[str, str] = {}
    inv: dict[str, str] = {}
    sw: dict[tuple[str, str, str], str] = {}
    a5: dict[tuple[str, str, str], str] = {}
    gc: dict[tuple[str, str, str], str] = {}
    g1cov: dict[tuple[str, str, str], str] = {}
    g1scope: dict[tuple[str, str, str], str] = {}
    g1class: dict[tuple[str, str, str, str], str] = {}
    ev: dict[str, str] = {}
    acquire_pos: dict[str, str] = {}
    ir_disjoint: dict[str, str] = {}
    ir_kept: dict[str, str] = {}
    cards: dict[tuple[str, str, str], str] = {}

    for line in text.splitlines():
        parts = line.split("\t")
        if parts[0] == "V" and len(parts) == 5:
            files[parts[1]] = (parts[2].split("=", 1)[1],
                               parts[3].split("=", 1)[1],
                               parts[4].split("=", 1)[1])
        elif parts[0] == "G" and len(parts) == 4:
            comps[(parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "P" and len(parts) == 7:
            providers[(parts[1], parts[2], parts[3], parts[4], parts[5])] = \
                parts[6].split("=", 1)[1]
        elif parts[0] == "W" and len(parts) == 5:
            spawns[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
        elif parts[0] == "X" and len(parts) == 3:
            refused[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "D" and len(parts) == 5:
            # The replayed column is ORDERED (that is the LIFO claim); the
            # other two are not — the reference flips `discharged` in place
            # and builds the E-Stop inventory in two passes, so neither has
            # an order the model claims. Compared sorted, and said so.
            dispositions[parts[1]] = (
                tuple(_cols(parts[2])),
                tuple(sorted(_cols(parts[3]))),
                tuple(sorted(_cols(parts[4]))),
            )
        elif parts[0] == "O" and len(parts) == 7:
            # `replayed` is compared as a SET: the model walks the log in
            # append order and `_roll_back` walks each record family
            # newest-first, and neither order is a claim the other makes (the
            # ordered LIFO claim is G7's, checked by the D row). `residue` is
            # `n/a` outside a roll-back, which is the model's own scope.
            # `flushed` and `owed` are the roll-forward's reading of the
            # deferral queue, `n/a` outside a roll-forward, and ORDERED: both
            # sides list the queue in log order.
            body = parts[4].split("=", 1)[1]
            fbody = parts[5].split("=", 1)[1]
            obody = parts[6].split("=", 1)[1]
            recoveries[parts[1]] = (
                parts[2].split("=", 1)[1],
                tuple(sorted(int(x) for x in _cols(parts[3]))),
                None if body == "n/a" else tuple(sorted(int(x)
                                                        for x in _cols(parts[4]))),
                None if fbody == "n/a" else tuple(int(x) for x in _cols(parts[5])),
                None if obody == "n/a" else tuple(int(x) for x in _cols(parts[6])),
            )
        elif parts[0] == "SK" and len(parts) == 6:
            # A8 split-step crash cut (issue #2740): outcome, the applied set,
            # the residue, and the world a recovery run leaves, each a SET of
            # seqs. `remaining` is where the crash window shows: a mutation
            # whose record was never written is in it.
            body = parts[4].split("=", 1)[1]
            splits[parts[1]] = (
                parts[2].split("=", 1)[1],
                tuple(sorted(int(x) for x in _cols(parts[3]))),
                None if body == "n/a" else tuple(sorted(int(x)
                                                        for x in _cols(parts[4]))),
                tuple(sorted(int(x) for x in _cols(parts[5]))),
            )
        elif parts[0] == "C" and len(parts) == 5:
            # G6 confinement: (file, comp, statement index) -> ok|fail.
            confinements[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
        elif parts[0] == "S8" and len(parts) == 5:
            # G8 boundary surface: (file, comp, index) -> sorted cap set, or
            # 'n/a' for a first-class-dispatch statement. Compared as a SET:
            # the model's `stmtSurface` folds heads in source order, which is
            # not an order either side claims, so both sort before comparing.
            body = parts[4].split("=", 1)[1]
            g8surface[(parts[1], parts[2], parts[3])] = (
                "n/a" if body == "n/a" else tuple(sorted(_cols(parts[4]))))
        elif parts[0] == "U5" and len(parts) == 5:
            # G5 teardown registrations: (file, comp, index) -> crossing count,
            # or 'n/a'. An integer, so a widened teardown is a larger number.
            body = parts[4].split("=", 1)[1]
            g5reg[(parts[1], parts[2], parts[3])] = (
                "n/a" if body == "n/a" else int(body))
        elif parts[0] == "A9" and len(parts) == 4:
            # A9 provide-block declaration, both directions: (file, comp) ->
            # ok|fail.
            a9[(parts[1], parts[2])] = parts[3].split("=", 1)[1]

        elif parts[0] == "CD" and len(parts) == 6:
            # G4 config-is-data: (file, owner kind, owner, field) -> ok|fail.
            configs[(parts[1], parts[2], parts[3], parts[4])] = \
                parts[5].split("=", 1)[1]
        elif parts[0] == "A2" and len(parts) == 4:
            # A2 ordering: (file, comp) -> ok|fail.
            a2[(parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "DF" and len(parts) == 3:
            # G4 deferred position (issue #1742): file -> ok|fail.
            deferred[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "GAQ" and len(parts) == 3:
            # G4 acquire position (issue #3838): file -> ok|fail.
            acquire_pos[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "EV" and len(parts) == 3:
            # G4 emission value (issues #2842, #2834): file -> ok|fail.
            ev[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "IRD" and len(parts) == 3:
            # G2 over the IR image (issue #2739): file -> ok|fail.
            ir_disjoint[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "IRS" and len(parts) == 3:
            # G2 over the IR image: the IR keeps the composition's slots.
            ir_kept[parts[1]] = parts[2].split("=", 1)[1]
        elif parts[0] == "AP" and len(parts) == 5:
            # The approval floor: (file, comp, crossing ord) -> ok|fail.
            approvals[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        elif parts[0] == "A1" and len(parts) == 5:
            # A1 async colour: (file, comp, site ord) -> ok|fail.
            async_sites[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        elif parts[0] == "A1S" and len(parts) == 5:
            # A1 signature colour: (file, comp, key.method) -> ok|fail.
            async_sigs[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        elif parts[0] == "MPV" and len(parts) == 4:
            places[(parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "MAV" and len(parts) == 5:
            model_reach[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        elif parts[0] == "CTV" and len(parts) == 4:
            # G-COUNCIL-SPLIT tie policy: (file, council) -> ok|fail.
            councils[(parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "TAINT" and len(parts) == 6:
            # G9 / G-SECRET-FLOW: file -> ok|fail. The class, label and hop
            # count ride in the middle columns so the row's own output shows
            # the walk the checker discovered; the KEY is the file, because a
            # compile stops at its first refusal and so exports at most one
            # taint row per file.
            g9[parts[1]] = parts[5]
        elif parts[0] == "RETAIN" and len(parts) == 10:
            # G-RETAIN: file -> ok|fail. The scope, sink, policy and the TWO
            # INSTANTS the rule compares ride in the middle columns so the
            # row's own output shows the deadline and the instant the checker
            # evaluated at — the whole point of the row, since the verdict is
            # a function of the file PLUS that instant. The KEY is the file,
            # because a compile stops at its first refusal and so exports at
            # most one retention row per file.
            retain[parts[1]] = parts[9]
        elif parts[0] == "INV" and len(parts) == 8:
            # G4 inverse (issue #2097): file -> ok|fail. The arm, the
            # acquisition, the verb the checker demanded, the spelling it
            # demanded and the site it refused ride in the middle columns so
            # the row's own output shows the acquisition and the demanded
            # spelling the verdict was read off — the whole point of the row.
            # The KEY is the file, because a compile stops at its first
            # refusal and so exports at most one inverse row per file.
            inv[parts[1]] = parts[7]
        elif parts[0] in ("PL", "IC", "MS") and len(parts) == 4:
            # the three declaration rules: (file, comp) -> ok|fail.
            {"PL": preludes, "IC": intercepts, "MS": methods}[parts[0]][
                (parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "G1" and len(parts) == 4:
            # G1 declared access: (file, comp) -> ok|fail.
            access[(parts[1], parts[2])] = parts[3].split("=", 1)[1]
        elif parts[0] == "BU" and len(parts) == 5:
            # G6 binding uniqueness: (file, comp, scope) -> ok|fail.
            bindings[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        elif parts[0] == "SW" and len(parts) == 8:
            # The witnessed-extern site-`undo` rule (issue #2098):
            # (file, comp, site index) -> ok|fail. The head, its
            # classification and the heads the site's `undo` spells ride in
            # the middle columns so the row's own output shows which extern
            # the site reached and what it spelled against it; the KEY is the
            # SITE, not the file, because a file may hold several witnessed
            # sites and the rule is stated per site.
            sw[(parts[1], parts[2], parts[3])] = parts[7]
        elif parts[0] == "A5" and len(parts) == 6:
            # Compensation accompanies an emission (issue #2114):
            # (file, extern, declared capability token) -> ok|fail. The
            # declaration's `compensate` column rides in the row so its own
            # output shows what it read, and the CLASS is not a column at all:
            # the row carries the DECLARED TOKEN, and both sides read the class
            # off it through their own copy of the registry (the reference's
            # `_a5_class`, the oracle's `legalToken`), which is what makes the
            # two copies' agreement a check rather than a restatement. The KEY
            # is the DECLARATION AT ITS TOKEN, because one extern may declare
            # several computer-use capabilities and the rule is stated at each.
            a5[(parts[1], parts[2], parts[3])] = parts[5]
        elif parts[0] == "GC" and len(parts) == 5:
            # G9 coverage (issue #2108): (file, component, scope) ->
            # ok|fail. The KEY is the SCOPE, not the file, because a file may
            # hold several scopes and the obligation is stated per scope — the
            # projection `RevLOracle.gcVerdicts` makes of the whole-body
            # `gcRowB`, so a failure names the scope that failed rather than
            # the body. `fail` here is coverage VIOLATED (the checker's walk
            # did not visit a statement the body declares), which is what
            # explains the two historical walk bugs; `ok` is coverage HELD.
            gc[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
        elif parts[0] == "G1C" and len(parts) == 5:
            # G1 coverage (issue #2744): (file, component, scope) -> ok|fail,
            # the projection of `coversAccessBodyB` per scope, as `GC` is for
            # G9. `fail` is coverage VIOLATED: the lowering walk did not visit
            # as many statements as a scope the body declares, or seeded a
            # different parameter set than that scope declares.
            g1cov[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
        elif parts[0] == "G1S" and len(parts) == 5:
            # G1 per scope (issue #2744): (file, component, scope) -> ok|fail,
            # no root the scope uses is undeclared.
            g1scope[(parts[1], parts[2], parts[3])] = parts[4].split("=", 1)[1]
        elif parts[0] == "G1R" and len(parts) == 6:
            # G1 per root (issue #2744): (file, component, scope, root) -> the
            # CLASS the model gave it, so the classification is compared and
            # not only the verdict it feeds.
            g1class[(parts[1], parts[2], parts[3], parts[4])] = \
                parts[5].split("=", 1)[1]
        elif parts[0] == "G1CM" and len(parts) == 5:
            # G1 coverage under a shortening (issue #2744): not a corpus
            # verdict, the Lean half of `g1coverage_coverage`'s ratchet, which
            # reads these rows from the oracle's output itself.
            continue
        elif parts[0] == "CARD" and len(parts) == 5:
            # Emission cardinality bound (item 260, issue #2743):
            # (file, component, capability token) -> ok|fail. The KEY is the
            # capability, because the checker reports one finite count per
            # capability and the model's command is drawn for that token.
            cards[(parts[1], parts[2], parts[3])] = \
                parts[4].split("=", 1)[1]
        else:
            raise SystemExit(f"differential oracle: malformed verdict row {line!r}")
    return Verdicts(files, comps, providers, spawns, refused, dispositions,
                    recoveries, confinements, g8surface, g5reg, a9, configs,
                    a2, deferred, approvals, bindings, access,
                    async_sites, async_sigs, preludes, intercepts, methods,
            places, model_reach, councils, g9, retain, inv, sw, a5, gc, g1cov,
            g1scope, g1class, ev, ir_disjoint, ir_kept, splits, cards,
            acquire_pos)



def _slots(provides: list[str], realms: dict[str, str]) -> list[tuple[str, str]]:
    """`RevL.Manifest.slots` — the `(key, realm)` pairs a component fills.
    An unisolated key sits in the shared realm (the empty string)."""
    return [(k, realms.get(k, "")) for k in provides]


def _ir_reference(mrows: list[list[str]],
                  jrrows: list[list[str]]) -> tuple[dict, dict]:
    """The REFERENCE verdicts for the IRD/IRS rows (issue #2739).

    Recomputed from the same two fact sets the oracle decides: the lowered
    document's `JR` rows (`provides`, `isolate`, and a role read from the
    document's own `manifest.templates`) and the model's own component facts
    (`M`). The document's static composition is its `member` rows.
    `disjoint` is Nodup over those slots, G2 read off the document instead of
    the AST. `kept` is multiset equality between those slots and the model's
    own composition's, the hypothesis `source_linkOK_ir_disjoint` takes: the
    half that fails when a lowering drops, adds, duplicates or moves a realm.
    The model's composition is the `M` rows its own role column calls a
    `member`, the same set the oracle's `comps` is.

    Also fills `_IR_ROWS` for `ir_coverage`: what the corpus exercised, kept
    beside the compared verdict the way `_CONFIG_FIELDS` is."""
    def csv(s: str) -> list[str]:
        return [] if s == "-" else [x for x in s.split(",") if x]

    def realms(s: str) -> dict[str, str]:
        out: dict[str, str] = {}
        for pair in csv(s):
            k, v = pair.split("=", 1)
            out[k] = v
        return out

    src: dict[str, list[tuple[str, str]]] = {}
    for r in mrows:
        if r[6] == "template":
            # The model's composition excludes a spawn target, as the linker
            # does (`lower._link`); the document side excludes it by its own
            # `templates` list, so the two exclusions are compared, not shared.
            continue
        rel, provs, rl = r[1], csv(r[4]), realms(r[5])
        src.setdefault(rel, []).extend((k, rl.get(k, "")) for k in provs)
    members: dict[str, list[tuple[str, str]]] = {}
    every: dict[str, list[tuple[str, str]]] = {}
    templates: dict[str, int] = {}
    for r in jrrows:
        rel, provs, rl, role = r[1], csv(r[3]), realms(r[4]), r[5]
        mine = [(k, rl.get(k, "")) for k in provs]
        every.setdefault(rel, []).extend(mine)
        if role == "template":
            templates[rel] = templates.get(rel, 0) + 1
        else:
            members.setdefault(rel, []).extend(mine)

    disjoint: dict[str, str] = {}
    kept: dict[str, str] = {}
    _IR_ROWS.clear()
    for rel in every:
        slots = members.get(rel, [])
        disjoint[rel] = "ok" if len(slots) == len(set(slots)) else "fail"
        kept[rel] = ("ok" if sorted(slots) == sorted(src.get(rel, []))
                     else "fail")
        # a spawn template whose slots would collide if it were composed: the
        # case the document's `templates` list exists to keep out
        collides = len(every[rel]) != len(set(every[rel]))
        _IR_ROWS[rel] = {
            "components": sum(1 for r in jrrows if r[1] == rel),
            "templates": templates.get(rel, 0),
            "slots": slots,
            "realms": sum(1 for _k, rl in slots if rl != ""),
            "template_collision": collides and disjoint[rel] == "ok",
        }
    return disjoint, kept


#: What the REFERENCE read out of the lowered IR documents, for `ir_coverage`:
#: file -> {"components", "templates", "slots", "realms",
#: "template_collision"}. Filled by `_ir_reference`.
_IR_ROWS: dict[str, dict] = {}


def _link_ok(comps: list[tuple[list[str], list[str], dict[str, str]]]) -> bool:
    """`RevL.Manifest.LinkOK` over the LOCAL composition, decided the same
    way the oracle decides it (see `Oracle.linkVerdict`): elide the
    requirements no in-file component provides — the linker adds no edge for
    a key with no provider — then admit components one at a time, each with
    distinct slots, none re-providing an admitted slot, and every consumed
    slot already admitted. A component that requires a key it provides
    itself keeps that requirement and can never be admitted, which is the
    linker's G3 self-provision refusal."""
    provided_all: set[tuple[str, str]] = set()
    for _reqs, provs, realms in comps:
        provided_all.update(_slots(provs, realms))
    local = [
        ([k for k in reqs if (k, realms.get(k, "")) in provided_all], provs, realms)
        for reqs, provs, realms in comps
    ]
    admitted: set[tuple[str, str]] = set()
    remaining = list(local)
    while remaining:
        for i, (reqs, provs, realms) in enumerate(remaining):
            if all((k, realms.get(k, "")) in admitted for k in reqs):
                mine = _slots(provs, realms)
                if len(mine) != len(set(mine)) or admitted & set(mine):
                    return False
                admitted.update(mine)
                remaining.pop(i)
                break
        else:
            return False
    return True


def reference_from_tsv(tsv: list[str]) -> Verdicts:
    """Reference verdicts, recomputed from the same TSV the oracle
    consumed. The capability half calls `src/revl/cap_order.py` — the real
    checker's algebra, not a restatement of it — so the diff compares the
    PROVED model (the Lean side) against the SHIPPED checker.

    V rows are FILE-WIDE: provision disjointness over `(key, realm)` slots,
    requirement closure, and linkability (`LinkOK`). G rows are
    PER-COMPONENT marker-rule (marker presence == interface declaration,
    incl. spawn-handle receivers). P rows are PER-PROVIDE-METHOD: a service
    declaration is an upper bound — the method's reached emission tokens
    must be within its declared bound (plain => none; any => free; scoped
    => the declared entries). W rows are PER-SPAWN-EDGE attenuation
    (item 66/294). CD rows are PER-CONFIG-FIELD config-is-data: every node
    the field's declared type reaches must be a data form (item 378).
    X rows carry a parse refusal through."""
    rows = [r.split("\t") for r in tsv]
    mrows = [r for r in rows if r and r[0] == "M" and len(r) == 7]
    jrrows = [r for r in rows if r and r[0] == "JR" and len(r) == 6]
    xrows = [r for r in rows if r and r[0] == "X" and len(r) == 3]
    urows = [r for r in rows if r and r[0] == "U" and len(r) == 7]
    brows = [r for r in rows if r and r[0] == "B" and len(r) == 5]
    qrows = [r for r in rows if r and r[0] == "Q" and len(r) == 5]
    arows = [r for r in rows if r and r[0] == "A" and len(r) == 4]
    frows = [r for r in rows if r and r[0] == "F" and len(r) == 9]
    krows = [r for r in rows if r and r[0] == "K" and len(r) == 5]
    srows = [r for r in rows if r and r[0] == "S" and len(r) == 4]
    harows = [r for r in rows if r and r[0] == "HA" and len(r) == 5]
    irows = [r for r in rows if r and r[0] == "I" and len(r) == 7]
    exrows = [r for r in rows if r and r[0] == "EX" and len(r) == 7]
    fnrows = [r for r in rows if r and r[0] == "FN" and len(r) == 5]
    pbrows = [r for r in rows if r and r[0] == "PB" and len(r) == 4]
    prrows = [r for r in rows if r and r[0] == "PR" and len(r) == 4]
    cfrows = [r for r in rows if r and r[0] == "CF" and len(r) == 6]
    cnrows = [r for r in rows if r and r[0] == "CN" and len(r) == 8]

    ems_by_file: dict[str, set[tuple[str, str]]] = {}
    bounds_by_file: dict[tuple[str, str, str], tuple[str, set[str]]] = {}
    for r in brows:
        # Only non-plain emissions (any/scoped) count for the G4 marker rule.
        # "plain" means no emission bound - it's a regular method, not a crossing.
        if r[4] != "plain":
            ems_by_file.setdefault(r[1], set()).add((r[2], r[3]))
        bounds_by_file[(r[1], r[2], r[3])] = (r[4], set())
    for r in qrows:
        key = (r[1], r[2], r[3])
        mode, ents = bounds_by_file.get(key, ("plain", set()))
        bounds_by_file[key] = (mode, ents | {r[4]})

    # Routed requirements (`PR` rows, item 162 binds) are resolved by the
    # linker per leg, never through the single-realm table; the V-row model
    # elides them from `requires` exactly as `Oracle.toLComponent` does.
    routed_by_comp: dict[tuple[str, str], list[str]] = {}
    for r in prrows:
        routed_by_comp.setdefault((r[1], r[2]), []).append(r[3])

    def _realms(row: list[str]) -> dict[str, str]:
        out: dict[str, str] = {}
        for chunk in row[5].split(","):
            if chunk:
                k, _, r = chunk.partition("=")
                out[k] = r
        return out

    files: dict[str, tuple[str, str, str]] = {}
    for rel in sorted({r[1] for r in mrows}):
        # Spawn TEMPLATES are runtime instances, not composition members
        # (`lower._link`'s `templates` exclusion), so they take no part in
        # the static G2/G3 table.
        fm = [r for r in mrows if r[1] == rel and r[6] != "template"]
        shaped = [([k for k in r[3].split(",")
                    if k and k not in routed_by_comp.get((rel, r[2]), [])],
                   [k for k in r[4].split(",") if k], _realms(r)) for r in fm]
        prov_slots = [s for _rq, pv, rl in shaped for s in _slots(pv, rl)]
        need_slots = [s for rq, _pv, rl in shaped for s in _slots(rq, rl)]
        files[rel] = (
            "ok" if len(prov_slots) == len(set(prov_slots)) else "fail",
            "ok" if all(s in set(prov_slots) for s in need_slots) else "fail",
            "ok" if _link_ok(shaped) else "fail",
        )

    comps: dict[tuple[str, str], str] = {}
    for r in mrows:
        rel, compn = r[1], r[2]
        ems = ems_by_file.get(rel, set())
        # U row: [U, file, comp, ctx, root, svc, meth]. A call inside an emit
        # head's argument list (`emitarg`) is judged as a plain one: the
        # checker's marker covers the head call alone (issue #1175), so only
        # the `emit` context legalizes an emission, and a marker written
        # inside the argument list (`emitnested`) is a violation outright.
        # A row on the `@host` pseudo-service is a host emission (see
        # `_record`): it is an emission by construction, as `Oracle.g4OK`
        # reads it.
        raw = any(
            u[2] == compn
            and (u[3] == "emitnested"
                 or ((u[3] == "emit")
                     != (u[5] == HOST_SERVICE or (u[5], u[6]) in ems)))
            for u in urows if u[1] == rel
        )
        # HA row: [HA, file, comp, verb, position]. The same G4 guarantee over
        # the acquisition fact: a host acquire verb outside a `bracket` is
        # refused (issue 334). The verb table is the SHIPPED one — this side is
        # the checker's, and the Lean oracle carries its own matching copy.
        acquire = any(
            h[2] == compn and h[3] in _HOST_ACQUIRE_VERBS and h[4] != "bracket"
            for h in harows if h[1] == rel
        )
        comps[(rel, compn)] = "fail" if (raw or acquire) else "ok"

    providers: dict[tuple[str, str, str, str, str], str] = {}
    # The BOUND surface reads the F row's bound spelling (column 8): the
    # reference names a crossing by the wiring key it went through when it
    # measures a provide method against its own service's declaration. Column
    # 9 is how the key was reached: a key is covered by its token, or by the
    # `k.m` of every crossing when each one names a verb of the key (`*` is
    # a crossing that does not: `emission_analysis._admit_required_scopes`,
    # issue #3485).
    fmethods: dict[tuple[str, str, str, str, str], dict[str, set[str]]] = {}
    for r in frows:
        fmethods.setdefault((r[1], r[2], r[3], r[4], r[5]), {}) \
            .setdefault(r[7], set()).add(r[8])
    for k, caps in fmethods.items():
        mode, ents = bounds_by_file.get((k[0], k[3], k[4]), ("plain", set()))
        if mode == "any":
            ok = True
        elif mode == "plain":
            ok = not caps
        else:
            ok = all(parse_cap(c).token in ents
                     or all(v != "*" and v in ents for v in vias)
                     for c, vias in caps.items())
        providers[k] = "ok" if ok else "fail"

    # ... and the ATTENUATION surface reads the same row's column 7, the
    # declared boundary. A and K carry that spelling and no other.
    owns: dict[tuple[str, str], set[str]] = {}
    for r in arows:
        owns.setdefault((r[1], r[2]), set()).add(r[3])
    for r in frows:
        owns.setdefault((r[1], r[2]), set()).add(r[6])
    held: dict[tuple[str, str], set[str]] = {k: set(v) for k, v in owns.items()}
    for r in krows:
        held.setdefault((r[1], r[2]), set()).add(r[4])
    edges_by_file: dict[str, list[tuple[str, str]]] = {}
    for r in srows:
        edges_by_file.setdefault(r[1], []).append((r[2], r[3]))
    # MPV / MAV verdicts (G-MODEL-PLACE, issue #1811): the placed arms
    # against the confidentiality origins, and each consulted role's reach
    # within the component's held set, by the spawn rule's own halves. The
    # rows are parsed here, ahead of the closure, because `ME` and `MRC` are
    # also what the closure's BASE reads below.
    conf_by_file: dict[str, set[str]] = {}
    mp_by: dict[tuple[str, str], list[tuple[str, str]]] = {}
    reach_by: dict[tuple[str, str], set[str]] = {}
    consulted_by: dict[tuple[str, str], set[str]] = {}
    for r in rows:
        if r and r[0] == "MO" and len(r) == 3:
            conf_by_file.setdefault(r[1], set()).add(r[2])
        elif r and r[0] == "MP" and len(r) == 7:
            mp_by.setdefault((r[1], r[2]), []).append((r[4], r[6]))
        elif r and r[0] == "MRC" and len(r) == 4:
            reach_by.setdefault((r[1], r[2]), set()).add(r[3])
        elif r and r[0] == "ME" and len(r) == 4:
            consulted_by.setdefault((r[1], r[2]), set()).add(r[3])
    # The MODEL-ROLE reach in the spawn surface (item 519 slice 3, issue
    # #1193): a child that routes through a role reaches whatever that role
    # reaches, so the surface the closure STARTS from is the component's own
    # crossings PLUS the reach of every role it consults (`ME` names the role,
    # `MRC` its reach -- the same `reach_by` the `MAV` row judges, so a role's
    # reach has ONE spelling in this file). `attenuation_halves` strips the
    # ceilings on the resource half, exactly as the closure's comparison does.
    closed: dict[tuple[str, str], set[str]] = {k: set(v) for k, v in owns.items()}
    for (rel, comp), consulted in consulted_by.items():
        for role in sorted(consulted):
            closed.setdefault((rel, comp), set()).update(
                reach_by.get((rel, role), set()))
    changed = True
    while changed:
        changed = False
        for rel, edges in edges_by_file.items():
            for parent, child in edges:
                before = len(closed.get((rel, parent), set()))
                closed.setdefault((rel, parent), set()).update(
                    closed.get((rel, child), set()))
                if len(closed[(rel, parent)]) != before:
                    changed = True
    places: dict[tuple[str, str], str] = {}
    model_reach: dict[tuple[str, str, str], str] = {}
    _MODEL_ROWS.clear()
    for key, arms in mp_by.items():
        conf = conf_by_file.get(key[0], set())
        ok = all(o not in conf or res == "on_device" for o, res in arms)
        places[key] = "ok" if ok else "fail"
        _MODEL_ROWS[("place",) + key] = (ok, any(o in conf for o, _r in arms))
    for r in rows:
        if r and r[0] == "ME" and len(r) == 4:
            hset = held.get((r[1], r[2]), set())
            rset = reach_by.get((r[1], r[3]), set())
            resource, ceiling = attenuation_halves(hset, rset)
            model_reach[(r[1], r[2], r[3])] = "ok" if resource and ceiling else "fail"
            _MODEL_ROWS[("reach", r[1], r[2], r[3])] = (resource and ceiling, True)

    # CTV verdicts (G-COUNCIL-SPLIT, issue #1811): each declared council's tie
    # outcome, recomputed here from the exported column. The vocabulary is
    # spelled out rather than read off `model_council.ADMITTING_TIE_OUTCOMES`,
    # so that widening the checker's list moves the checker alone and the
    # reference's `fail` becomes the harness's `missed-G-COUNCIL-SPLIT`.
    councils: dict[tuple[str, str], str] = {}
    _COUNCIL_ROWS.clear()
    for r in rows:
        if r and r[0] == "CV" and len(r) == 4:
            ok = r[3] not in COUNCIL_ADMITTING_TIES
            councils[(r[1], r[2])] = "ok" if ok else "fail"
            _COUNCIL_ROWS[(r[1], r[2])] = ok

    # TAINT verdicts (G9 / G-SECRET-FLOW, issue #1811 group 2): the rule at the
    # sink class and the label the checker's OWN refusal discovered,
    # recomputed here from the exported columns. `_g9_admits` and
    # `TAINT_ORIGIN_NAMES` are harness-spelled, not imported from
    # `RevL.Lemmas.Admits` or `G9Flow.sinkOfClass`, so widening the model's
    # rule moves the model alone and the reference's `fail` becomes the
    # harness's `missed-G9`. THE RULE ON THE CORPUS: the walk is the one the
    # checker reported, so this recomputes the RULE and says nothing about the
    # checker's coverage of the walk. That half is the `GB`/`GP`/`GW`/`GC`
    # rows below (issue #2108), NOT roadmap item 418 step 9 — that step's
    # "after an operational semantics exists" is the precondition for stating
    # the obligation, not the obligation.
    #
    # Polarity as for every other row: `ok` is the rule HOLDING (the sink
    # admits the label the checker discovered) and `fail` is the rule VIOLATED
    # (the sink does not). So a `fail` is what explains a checker refusal, and
    # `ok` is the fatal `missed-G9`.
    g9: dict[str, str] = {}
    _G9_ROWS.clear()
    for r in rows:
        if r and r[0] == "TAINT" and len(r) == 9:
            label = _g9_label([x for x in r[6].split(",") if x])
            admits = _g9_admits(r[4], [] if label is None else label)
            g9[r[1]] = "ok" if admits else "fail"
            _G9_ROWS[r[1]] = (r[4], label or [], admits, r[7], r[8])

    # RETAIN verdicts (G-RETAIN, issue #1811 group 3): the rule at the scope,
    # sink, walk and TWO INSTANTS the checker's OWN refusal reported,
    # recomputed here from the exported columns. `_gretain_holds` and
    # `GRETAIN_SCOPES` are harness-spelled, not imported from
    # `RevL.GRetain.rowB` or `sinkOfScope`, so changing the model alone moves
    # the model and the reference's `fail` becomes the harness's
    # `missed-G-RETAIN`. The instant is an INPUT here rather than a fact read
    # off the clock, which is the whole reason the row carries it: the harness
    # pinned it (above) and the checker compared against that pin. THE RULE ON
    # THE CORPUS: the sink and the walk are the ones the checker reported, so
    # this recomputes the RULE and says nothing about the checker's coverage of
    # the walk — still unclaimed for RETAIN, and NOT roadmap item 418 step 9;
    # issue #2108 discharged that obligation for the G9 walk alone.
    #
    # Polarity as for every other row: `ok` is the rule HOLDING (the deadline
    # had not passed at the reported instant) and `fail` is the rule VIOLATED
    # (it had). So a `fail` is what explains a checker refusal, and `ok` is the
    # fatal `missed-G-RETAIN`.
    retain: dict[str, str] = {}
    _GRETAIN_ROWS.clear()
    for r in rows:
        if r and r[0] == "RETAIN" and len(r) == 11:
            holds = _gretain_holds(r[4], r[5], r[9], int(r[7]), int(r[8]))
            retain[r[1]] = "ok" if holds else "fail"
            _GRETAIN_ROWS[r[1]] = (r[4], r[5], r[6], int(r[7]), int(r[8]),
                                   r[9], r[10], holds)

    # G4 inverse verdicts (issue #2097): the rule at the arm, acquisition,
    # demanded verb and spelling the checker's OWN refusal reported, recomputed
    # here from the exported columns. `_g4inverse_holds` and the two tables
    # (`G4INV_HOST_RELEASE`, `G4INV_WRITE_INVERSE`) are harness-spelled, not
    # imported from `RevL.G4Inverse.rowB`, so changing the model alone moves
    # the model and the reference's `fail` becomes the harness's `missed-G4`.
    # THE RULE ON THE CORPUS: the site and the demanded spelling are the ones
    # the checker reported, so this recomputes the RULE and says nothing about
    # the checker's coverage of the walk — still unclaimed for the inverse
    # walk, and NOT roadmap item 418 step 9; issue #2108 discharged that
    # obligation for the G9 walk alone.
    #
    # Polarity as for every other row: `ok` is the rule HOLDING and `fail` is
    # the rule VIOLATED. A refusal at a site that is not the demanded spelling
    # is exactly a VIOLATION, so a `fail` is what explains a checker refusal
    # and `ok` is the fatal `missed-G4`.
    inv: dict[str, str] = {}
    _G4INV_ROWS.clear()
    for r in rows:
        if r and r[0] == "INV" and len(r) == 9:
            holds = _g4inverse_holds(r[4], r[5], r[6], r[7], r[8])
            inv[r[1]] = "ok" if holds else "fail"
            _G4INV_ROWS[r[1]] = (r[4], r[5], r[6], r[7], r[8], holds)
    # WITNESSED SITE-`UNDO` verdicts (issue #2098): the rule at the site's
    # acquisition head class and the site `undo` the export carries,
    # recomputed here from the exported columns. `_sw_holds` is
    # harness-spelled, not imported from `RevL.G4Witnessed.legalB`, so
    # changing the model alone moves the model and the reference's `fail`
    # becomes the harness's `missed-G4`. THE RULE ON THE CORPUS: the site is
    # the one the checker's own refusal named, so this recomputes the RULE
    # and says nothing about the checker's coverage of the site walk —
    # still unclaimed, and NOT roadmap item 418 step 9; issue #2108
    # discharged that obligation for the G9 walk alone.
    #
    # Polarity as for every other row: `ok` is the rule HOLDING (the site
    # reaches a head that is not a `witnessed` extern, or spells no `undo`)
    # and `fail` is the rule VIOLATED (a `witnessed` head spelled against a
    # non-empty `undo`). So a `fail` is what explains a checker refusal, and
    # `ok` is the fatal `missed-G4`.
    sw: dict[tuple[str, str, str], str] = {}
    _SW_ROWS.clear()
    for r in rows:
        if r and r[0] == "SW" and len(r) == 7:
            undo = [x for x in r[6].split(",") if x]
            holds = _sw_holds(r[5], undo)
            sw[(r[1], r[2], r[3])] = "ok" if holds else "fail"
            _SW_ROWS[(r[1], r[2], r[3])] = (r[4], r[5], undo, holds)

    # COMPENSATION ACCOMPANIES AN EMISSION (issue #2114): the rule at the
    # declaration's own capability token and its `compensate` column,
    # recomputed here from the exported columns. `_a5_holds` is
    # harness-spelled, not imported from `RevL.A5.legalB`, so changing the
    # model alone moves the model and the reference's `fail` becomes the
    # harness's `missed-G4`. THE RULE ON THE CORPUS: the class is read off
    # the DECLARED TOKEN, so this recomputes the RULE and says nothing about
    # the checker's coverage of the extern walk.
    #
    # Polarity as for every other row: `ok` is the rule HOLDING (a
    # `compensatable` declaration with its `compensate` slot filled, or a
    # class the rule does not reach) and `fail` is the rule VIOLATED. So a
    # `fail` is what explains a checker refusal, and `ok` over a refused
    # file is the fatal `missed-G4`.
    a5: dict[tuple[str, str, str], str] = {}
    _A5_ROWS.clear()
    for r in rows:
        if r and r[0] == "A5" and len(r) == 5:
            cls = _a5_class(r[3])
            has = r[4] == "yes"
            holds = _a5_holds(cls, has)
            a5[(r[1], r[2], r[3])] = "ok" if holds else "fail"
            _A5_ROWS[(r[1], r[2], r[3])] = (cls, has, holds)

    # GC rows: G9 coverage (issue #2108), the reference's own verdict.
    #
    # THE RULE IS THE THREE CONJUNCTS `RevL.G9Coverage.coversBodyB` NAMES —
    # the walk's scope LABELS, its visited-STATEMENT counts and its seeded
    # PARAMETERS — recomputed here in Python from the three export rows, so a
    # model change alone surfaces as a mismatch rather than agreeing with
    # itself. `GB`/`GP` are the body as the PARSE and the taint model see it;
    # `GW` is the walk the checker PERFORMED. The verdict is projected per
    # scope, out to the longer of the two lists, so a walk that opened FEWER
    # scopes than the body still yields a named `fail` for the missing one.
    gc: dict[tuple[str, str, str], str] = {}
    gc_bodies: dict[tuple[str, str], list] = {}
    gc_walks: dict[tuple[str, str], list] = {}
    gc_order: list[tuple[str, str]] = []
    for r in rows:
        if not r:
            continue
        if r[0] == "GB" and len(r) == 4:
            key = (r[1], r[2])
            if key not in gc_order:
                gc_order.append(key)
            scopes = gc_bodies.setdefault(key, [])
            if int(r[3]):
                scopes.append(("activation", int(r[3]), []))
        elif r[0] == "GP" and len(r) == 7:
            key = (r[1], r[2])
            if key not in gc_order:
                gc_order.append(key)
            gc_bodies.setdefault(key, []).append(
                (f"{r[3]}.{r[4]}", int(r[5]), _gc_params(r[6])))
        elif r[0] == "GW" and len(r) == 7:
            key = (r[1], r[2])
            if key not in gc_order:
                gc_order.append(key)
            gc_walks.setdefault(key, []).append(
                (r[3], int(r[4]), _gc_params(r[5])))
    for key in gc_order:
        rel, comp = key
        for label, verdict in _gc_covers(gc_bodies.get(key, []),
                                         gc_walks.get(key, [])):
            gc[(rel, comp, label)] = verdict

    # G1C rows: declared-access coverage (issue #2744), the reference's own
    # verdict, recomputed independently from the three export rows in Python.
    # `G1B`/`G1P` are the body as the PARSE sees it; `G1W` is the lowering walk
    # the checker PERFORMED. Same projection as GC: per scope, out to the
    # longer of the two lists, so a walk that opened FEWER scopes still yields
    # a named `fail` for the missing one.
    g1cov: dict[tuple[str, str, str], str] = {}
    g1scope: dict[tuple[str, str, str], str] = {}
    g1class: dict[tuple[str, str, str, str], str] = {}
    g1_bodies: dict[tuple[str, str], list] = {}
    g1_walks: dict[tuple[str, str], list] = {}
    g1_order: list[tuple[str, str]] = []
    for r in rows:
        if not r:
            continue
        if r[0] == "G1B" and len(r) == 4:
            key = (r[1], r[2])
            if key not in g1_order:
                g1_order.append(key)
            scopes = g1_bodies.setdefault(key, [])
            if int(r[3]):
                scopes.append(("activation", int(r[3]), []))
        elif r[0] == "G1P" and len(r) == 7:
            key = (r[1], r[2])
            if key not in g1_order:
                g1_order.append(key)
            g1_bodies.setdefault(key, []).append(
                (f"{r[3]}.{r[4]}", int(r[5]), _g1_params(r[6])))
        elif r[0] == "G1W" and len(r) == 6:
            key = (r[1], r[2])
            if key not in g1_order:
                g1_order.append(key)
            g1_walks.setdefault(key, []).append(
                (r[3], int(r[4]), _g1_params(r[5])))
    for key in g1_order:
        rel, comp = key
        for label, verdict in _g1_covers(g1_bodies.get(key, []),
                                         g1_walks.get(key, [])):
            g1cov[(rel, comp, label)] = verdict

    spawns: dict[tuple[str, str, str], str] = {}
    _ATTENUATION_HALVES.clear()
    for r in srows:
        rel, parent, child = r[1], r[2], r[3]
        hset = held.get((rel, parent), set())
        rset = closed.get((rel, child), set())
        resource, ceiling = attenuation_halves(hset, rset)
        spawns[(rel, parent, child)] = "ok" if resource and ceiling else "fail"
        # Whether this edge binds a ceiling parameter AT ALL is what tells an
        # agreeing row from an unexercised one (`attenuation_coverage`).
        has_ceiling = any(
            cap_order.is_ceiling(name)
            for cap in (parse_cap(c) for c in hset | rset)
            for name, _v in cap.params)
        _ATTENUATION_HALVES[(rel, parent, child)] = (resource, ceiling,
                                                     has_ceiling)

    refused = {r[1]: r[2] for r in xrows}

    # D rows: the G7 teardown disposition, OBSERVED. The stack shape and the
    # verdict come off the same TSV the Lean side read; what each entry's fate
    # was comes from actually running `backends/python/runtime.py` over it.
    erows = [r for r in rows if r and r[0] == "E" and len(r) == 5]
    jrows = [r for r in rows if r and r[0] == "J" and len(r) == 3]
    stacks: dict[str, list] = {}
    for r in erows:
        stacks.setdefault(r[1], []).append((r[4], r[3]))
    dispositions: dict[str, tuple[tuple, tuple, tuple]] = {}
    for r in jrows:
        ran, discharged, stranded = teardown_observation(
            stacks.get(r[1], []), r[2])
        dispositions[r[1]] = (tuple(ran), tuple(sorted(discharged)),
                              tuple(sorted(stranded)))

    # O rows: the A8/R4 crash-recovery disposition, OBSERVED. The records come
    # off the same TSV the Lean side read; what recover DID with them comes
    # from actually running `src/revl/recovery.py` over a WAL carrying them.
    _RECOVERY_MARKS.clear()
    recoveries: dict[str, tuple] = {}
    for name, records, failing in _wal_logs():
        outcome, applied, residue, flushed, owed = recovery_observation(
            name, records, failing)
        recoveries[name] = (outcome, tuple(applied),
                            None if residue is None else tuple(residue),
                            None if flushed is None else tuple(flushed),
                            None if owed is None else tuple(owed))
    # SK rows: the split-step crash cuts, run through the real WAL reader and
    # `recover` in the order the runtime writes them.
    splits: dict[str, tuple] = {}
    _SPLIT_MARKS.clear()
    for name, codes, cut in _split_scenarios():
        splits[name] = split_observation(name, codes, cut)

    # C rows: G6 confinement, computed INDEPENDENTLY of admission. A
    # component's declared context is its require locals (M) together with the
    # roots its require-held caps bind (K) -- the names a body may legitimately
    # reach through. A reconstructed statement is confined iff every head-root
    # it reaches is one of those declared roots. This is the same head-roots
    # membership the Lean side decides with `confinedB`, computed here from the
    # SAME TSV rather than from either side's admission judgment: a leaking
    # head is a `fail` on both sides, so the row bites without needing an
    # admitted violation (which the checker refuses at parse, see the G6
    # fixtures) to point at.
    def _root(h: str) -> str:
        return h.split(".", 1)[0]

    requires_by_comp: dict[tuple[str, str], list[str]] = {}
    for r in mrows:
        requires_by_comp[(r[1], r[2])] = [k for k in r[3].split(",") if k]
    kbinds_by_comp: dict[tuple[str, str], set[str]] = {}
    for r in krows:
        kbinds_by_comp.setdefault((r[1], r[2]), set()).add(r[3])

    _CONFINEMENTS.clear()
    confinements: dict[tuple[str, str, str], str] = {}
    for r in irows:
        rel, compn, index, kind = r[1], r[2], r[3], r[4]
        heads = [h for h in r[5].split(",") if h]
        inverse = [h for h in r[6].split(",") if h]
        reach = heads + inverse if kind == "effect" else heads
        declared = set(requires_by_comp.get((rel, compn), [])) \
            | kbinds_by_comp.get((rel, compn), set())
        leaked = {_root(h) for h in reach} - declared
        confinements[(rel, compn, index)] = "ok" if not leaked else "fail"
        _CONFINEMENTS[(rel, compn, index)] = (not leaked, len(reach), len(leaked))

    # S8/U5 rows (G8 boundary surface, G5 teardown purity; issue 276),
    # recomputed INDEPENDENTLY from the EX/FN/PG rows: the same model fold the
    # oracle runs, implemented a second time in Python, so the diff is two
    # implementations over one `Prog`. `_prog_reach` is the reach fixed point;
    # `star`-tainted statements are `n/a` (outside the model), decided from
    # the same FN `star` column both sides read.
    externs_by_file: dict[str, dict[str, tuple[str, list[str]]]] = {}
    fns_by_file: dict[str, dict[str, list[str]]] = {}
    fnstar_by_file: dict[str, dict[str, bool]] = {}
    for r in exrows:
        externs_by_file.setdefault(r[1], {})[r[2]] = (
            r[3], [c for c in r[6].split(",") if c])
    for r in fnrows:
        fns_by_file.setdefault(r[1], {})[r[2]] = [c for c in r[3].split(",") if c]
        fnstar_by_file.setdefault(r[1], {})[r[2]] = r[4] == "star"

    _G8_SURFACES.clear()
    _G5_REGS.clear()
    g8surface: dict[tuple[str, str, str], object] = {}
    g5reg: dict[tuple[str, str, str], object] = {}
    reach_cache: dict[str, tuple] = {}
    for r in irows:
        rel, compn, index, kind = r[1], r[2], r[3], r[4]
        heads = [h for h in r[5].split(",") if h]
        inverse = [h for h in r[6].split(",") if h]
        if rel not in reach_cache:
            rc, rx, rn = _prog_reach(externs_by_file.get(rel, {}),
                                     fns_by_file.get(rel, {}))
            reach_cache[rel] = (rc, rx, _star_tainted(
                fnstar_by_file.get(rel, {}), rn))
        reach_caps, reach_crosses, tainted = reach_cache[rel]
        stmt_heads = heads + inverse if kind == "effect" else heads
        if any(h in tainted for h in stmt_heads):
            g8surface[(rel, compn, index)] = "n/a"
        else:
            caps: set[str] = set()
            for h in stmt_heads:
                caps |= reach_caps.get(h, frozenset())
            surf = tuple(sorted(caps))
            g8surface[(rel, compn, index)] = surf
            _G8_SURFACES[(rel, compn, index)] = surf
        if kind == "effect":
            if any(h in tainted for h in inverse):
                g5reg[(rel, compn, index)] = "n/a"
            else:
                n = sum(1 for h in inverse if reach_crosses.get(h, False))
                g5reg[(rel, compn, index)] = n
                _G5_REGS[(rel, compn, index)] = n

    # CD verdicts (G4 config-is-data, issue 1161). The rule is the ALLOWLIST
    # and nothing else: a config field is data iff every node its declared type
    # reaches is a data form. The decomposition is the exporter's (the shipped
    # tables did the classifying); the judgment is stated here and, separately,
    # in `Oracle.configDataOK`.
    config_nodes: dict[tuple[str, str, str, str], list[str]] = {}
    for r in cnrows:
        config_nodes.setdefault((r[1], r[2], r[3], r[4]), []).append(r[6])
    configs: dict[tuple[str, str, str, str], str] = {}
    for r in cfrows:
        key = (r[1], r[2], r[3], r[4])
        forms = config_nodes.get(key, [])
        configs[key] = ("ok" if all(f in CONFIG_DATA_FORMS for f in forms)
                        else "fail")
        _CONFIG_FIELDS[key] = (configs[key], tuple(forms))

    # A9 rows (issues 1167 / #1172), both directions: every installed provide
    # BLOCK's key is declared in the `provides` CLAUSE, and every declared
    # key is installed by a block or by a `realms(...)` route. The clause
    # comes off the M row, the blocks off the PB rows and the routes off the
    # PR rows — three facts the exporter reads off three different AST nodes
    # — so this is membership between lists, recomputed here without the
    # Lean side's `Installed` structure. One row per component that declares
    # or installs anything: a component with neither would agree vacuously.
    _A9_ROWS.clear()
    provides_by_comp: dict[tuple[str, str], list[str]] = {}
    for r in mrows:
        provides_by_comp[(r[1], r[2])] = [k for k in r[4].split(",") if k]
    blocks_by_comp: dict[tuple[str, str], list[str]] = {}
    for r in pbrows:
        blocks_by_comp.setdefault((r[1], r[2]), []).append(r[3])
    a9: dict[tuple[str, str], str] = {}
    for key in sorted(set(provides_by_comp) | set(blocks_by_comp)):
        declared = provides_by_comp.get(key, [])
        blocks = blocks_by_comp.get(key, [])
        routed = routed_by_comp.get(key, [])
        if not declared and not blocks:
            continue
        undeclared = [k for k in blocks if k not in declared]
        uninstalled = [k for k in declared if k not in blocks and k not in routed]
        a9[key] = "ok" if not (undeclared or uninstalled) else "fail"
        _A9_ROWS[key] = (not undeclared, not uninstalled, len(blocks), len(routed))

    # A2 rows (no acquisition after a provision, issue 1166), recomputed
    # INDEPENDENTLY from the AQ rows: the checker's own rule
    # (`lower._dispatch_action`) folded over the body in index order — a flag
    # set at the first `provide`, an `acquire` refused while it is set. One
    # verdict per component the M rows name, so a body with no statements is
    # a (vacuous) `ok` on both sides rather than a missing row.
    aqrows = [r for r in rows if r and r[0] == "AQ" and len(r) == 5]
    bodies: dict[tuple[str, str], list[tuple[int, str]]] = {}
    for r in aqrows:
        bodies.setdefault((r[1], r[2]), []).append((int(r[3]), r[4]))
    _A2_BODIES.clear()
    a2: dict[tuple[str, str], str] = {}
    for r in mrows:
        key = (r[1], r[2])
        seen = False
        ok = True
        n_acq = n_prov = 0
        for _ord, kind in sorted(bodies.get(key, [])):
            if kind == "provide":
                seen = True
                n_prov += 1
            elif kind == "acquire":
                n_acq += 1
                if seen:
                    ok = False
        a2[key] = "ok" if ok else "fail"
        _A2_BODIES[key] = (ok, n_acq, n_prov)

    # DF rows (G4 deferred position, issue #1742), recomputed INDEPENDENTLY
    # from the DR rows with the checker's own rule (`lower.
    # _refuse_teardown_externs_in_fn_bodies`): a component walk records
    # value references only, so a call (bare or inside an arrow) is legal
    # there, and in a `fn` or `test` body every reach is refused. One verdict
    # per file the M rows name.
    drrows = [r for r in rows if r and r[0] == "DR" and len(r) == 6]
    _DEFERRED_FILES.clear()
    deferred: dict[str, str] = {}
    for rel in sorted({r[1] for r in mrows}):
        mine = [(r[2], r[5]) for r in drrows if r[1] == rel]
        bad = [(sc, pos) for sc, pos in mine
               if sc != "component" or pos == "value"]
        deferred[rel] = "fail" if bad else "ok"
        _DEFERRED_FILES[rel] = (not bad, frozenset(mine))

    # GAQ rows (G4 acquire position, issue #3838), recomputed INDEPENDENTLY
    # from the GAP rows with the checker's own rule (`lower._do_registering`):
    # a let-effect bind inside a provide-method body is legal only when its
    # acquisition is `spawn`, a result-declared host verb or a `witnessed`
    # extern; any `other` site refuses the file. One verdict per file that
    # carries a site; a file with no site has no row and no verdict.
    gaprows = [r for r in rows if r and r[0] == "GAP" and len(r) == 7]
    _ACQUIRE_POSITION_FILES.clear()
    acquire_pos: dict[str, str] = {}
    for rel in sorted({r[1] for r in gaprows}):
        mine = [r[6] for r in gaprows if r[1] == rel]
        bad = [c for c in mine if c == "other"]
        acquire_pos[rel] = "fail" if bad else "ok"
        _ACQUIRE_POSITION_FILES[rel] = (not bad, frozenset(mine))

    # EV rows (G4 emission value, issues #2842 and #2834), recomputed
    # INDEPENDENTLY from the EVR rows with the checker's own rule (`lower.
    # _refuse_effect_position_bound_externs_in_fn_body` and the component
    # pure-expression check): a call is legal in either scope, a call inside
    # an arrow is legal in a component (the marker rule decides it there) and
    # refused in a `fn` body, and a value reference is refused everywhere.
    evrows = [r for r in rows if r and r[0] == "EVR" and len(r) == 6]
    _EMISSION_VALUE_FILES.clear()
    ev: dict[str, str] = {}
    for rel in sorted({r[1] for r in mrows}):
        mine = [(r[2], r[5]) for r in evrows if r[1] == rel]
        bad = [(sc, pos) for sc, pos in mine
               if pos == "value" or (sc == "fn" and pos == "arrow")]
        ev[rel] = "fail" if bad else "ok"
        _EMISSION_VALUE_FILES[rel] = (not bad, frozenset(mine))

    # AP rows (the approval floor, issue #1455), recomputed from the AR/AX/AE
    # rows with the checker's own coverage test (`lower._approval_covers`):
    # every token the crossing reaches that the file requires approval for
    # must be covered by the crossing's edge. One verdict per crossing that
    # has an AX row.
    required_by_file: dict[str, set[str]] = {}
    for r in rows:
        if r and r[0] == "AR" and len(r) == 3:
            required_by_file.setdefault(r[1], set()).add(r[2])
    crossing_tokens: dict[tuple[str, str, str], set[str]] = {}
    crossing_edge: dict[tuple[str, str, str], str] = {}
    for r in rows:
        if r and r[0] == "AX" and len(r) == 5:
            crossing_tokens.setdefault((r[1], r[2], r[3]), set()).add(r[4])
        elif r and r[0] == "AE" and len(r) == 5:
            crossing_edge[(r[1], r[2], r[3])] = r[4]
    _APPROVAL_ROWS.clear()
    approvals: dict[tuple[str, str, str], str] = {}
    bindings: dict[tuple[str, str, str], str] = {}
    access: dict[tuple[str, str], str] = {}
    async_sites: dict[tuple[str, str, str], str] = {}
    async_sigs: dict[tuple[str, str, str], str] = {}
    preludes: dict[tuple[str, str], str] = {}
    intercepts: dict[tuple[str, str], str] = {}
    methods: dict[tuple[str, str], str] = {}
    for key, tokens in crossing_tokens.items():
        needed = tokens & required_by_file.get(key[0], set())
        edge = crossing_edge.get(key)
        ok = all(edge is not None and _approval_covers(edge, t) for t in needed)
        approvals[key] = "ok" if ok else "fail"
        _APPROVAL_ROWS[key] = (ok, edge is not None, bool(needed))

    # BU verdicts (G6 binding uniqueness, issue #1812), recomputed from the BE
    # rows: one verdict per scope.
    scope_steps: dict[tuple[str, str, str], list[tuple[int, str, str]]] = {}
    for r in rows:
        if r and r[0] == "BE" and len(r) == 7:
            scope_steps.setdefault((r[1], r[2], r[3]), []).append(
                (int(r[4]), r[5], r[6]))
    _BINDING_ROWS.clear()
    for key, steps in scope_steps.items():
        steps.sort()
        seed = [n for _o, k, n in steps if k == "seed"]
        events = [(k, n) for _o, k, n in steps if k != "seed"]
        ok = binding_verdict(seed, events)
        bindings[key] = "ok" if ok else "fail"
        _BINDING_ROWS[key] = (ok, sum(1 for k, _n in events if k == "bind"),
                              any(k == "enter" for k, _n in events))

    # G1 verdicts (declared access, issues #1807, #2744 and #3838), recomputed
    # from the M, GAS, GAU, GAL and GEV rows. The CLASSIFICATION is recomputed
    # here in Python, per scope, by folding the scope's GEV event stream (block
    # scope, issue #3838): a use is IN VIEW when its root sits in some block
    # of the stack at that point in the walk, and a root is `bound` where any
    # of its uses is in view, resolves to what the file says it is, or is a
    # declared requirement or undeclared (`_g1_event_class`). A scope is
    # admitted when no root is undeclared, and a component when every scope
    # is. `GAL` (the scope's top-level bindings) remains the surface the
    # coverage ratchet pools; the verdict reads the stream.
    g1_scopes: dict[tuple[str, str], list[str]] = {}
    g1_uses: dict[tuple[str, str, str], dict[str, str]] = {}
    g1_bound: dict[tuple[str, str, str], set[str]] = {}
    g1_events: dict[tuple[str, str, str], list[tuple[int, str, str]]] = {}
    for r in rows:
        if not r:
            continue
        if r[0] == "GAS" and len(r) == 4:
            g1_scopes.setdefault((r[1], r[2]), []).append(r[3])
        elif r[0] == "GAU" and len(r) == 6:
            g1_uses.setdefault((r[1], r[2], r[3]), {})[r[4]] = r[5]
        elif r[0] == "GAL" and len(r) == 5:
            g1_bound.setdefault((r[1], r[2], r[3]), set()).add(r[4])
        elif r[0] == "GEV" and len(r) == 7:
            g1_events.setdefault((r[1], r[2], r[3]), []).append(
                (int(r[4]), r[5], r[6]))
    _ACCESS_ROWS.clear()
    _ACCESS_FACTS.clear()
    _ACCESS_ROOT_CLASSES.clear()
    for r in mrows:
        key = (r[1], r[2])
        declared = {x for x in r[3].split(",") if x}
        ok = True
        seen_classes: set[str] = set()
        facts = []
        for label in g1_scopes.get(key, []):
            skey = (r[1], r[2], label)
            bound = g1_bound.get(skey, set())
            uses = g1_uses.get(skey, {})
            events = sorted(g1_events.get(skey, []))
            classes = _g1_scope_classes(declared, uses, events)
            scope_ok = True
            for root in sorted(uses):
                cls = classes.get(root) or _g1_event_class(
                    declared, uses[root], root, False)
                g1class[(r[1], r[2], label, root)] = cls
                _ACCESS_ROOT_CLASSES[(r[1], r[2], label, root)] = cls
                seen_classes.add(cls)
                scope_ok = scope_ok and cls != "undeclared"
            g1scope[skey] = "ok" if scope_ok else "fail"
            ok = ok and scope_ok
            facts.append((label, bound, uses))
        access[key] = "ok" if ok else "fail"
        _ACCESS_ROWS[key] = (ok, seen_classes)
        _ACCESS_FACTS[key] = (declared, facts)

    # A1 verdicts (async colour, issue #1808), recomputed from the AN, FN and
    # AS rows with a true fixed point, and the AG signature rows.
    anames: dict[str, set[str]] = {}
    for r in rows:
        if r and r[0] == "AN" and len(r) == 3:
            anames.setdefault(r[1], set()).add(r[2])
    reach_by_file: dict[str, set[str]] = {}
    _ASYNC_ROWS.clear()
    for r in rows:
        if r and r[0] == "AS" and len(r) == 6:
            rel = r[1]
            if rel not in reach_by_file:
                reach_by_file[rel] = async_reaching(
                    anames.get(rel, set()), fns_by_file.get(rel, {}))
            heads = [h for h in r[5].split(",") if h]
            reaches = any(h in reach_by_file[rel] for h in heads)
            ok = async_site_ok(r[4], reaches)
            async_sites[(r[1], r[2], r[3])] = "ok" if ok else "fail"
            _ASYNC_ROWS[(r[1], r[2], r[3])] = (ok, r[4], reaches)
        elif r and r[0] == "AG" and len(r) == 6:
            async_sigs[(r[1], r[2], r[3])] = "ok" if r[4] == r[5] else "fail"

    # PL / IC / MS verdicts (issue #1809), recomputed from the PS, IT, MC, M
    # and B rows.
    steps_by: dict[tuple[str, str], list[tuple[int, str]]] = {}
    targets_by: dict[tuple[str, str], set[str]] = {}
    calls_by: dict[tuple[str, str], set[tuple[str, str]]] = {}
    for r in rows:
        if r and r[0] == "PS" and len(r) == 5:
            steps_by.setdefault((r[1], r[2]), []).append((int(r[3]), r[4]))
        elif r and r[0] == "IT" and len(r) == 4:
            targets_by.setdefault((r[1], r[2]), set()).add(r[3])
        elif r and r[0] == "MC" and len(r) == 5:
            calls_by.setdefault((r[1], r[2]), set()).add((r[3], r[4]))
    table_by: dict[str, set[tuple[str, str]]] = {}
    for r in brows:
        table_by.setdefault(r[1], set()).add((r[2], r[3]))
    _PRELUDE_ROWS.clear()
    for r in mrows:
        key = (r[1], r[2])
        requires = {x for x in r[3].split(",") if x}
        provides = {x for x in r[4].split(",") if x}
        steps = [k for _o, k in sorted(steps_by.get(key, []))]
        preludes[key] = "ok" if prelude_ok(steps) else "fail"
        bad_targets = {t for t in targets_by.get(key, set())
                       if t in provides and t not in requires}
        intercepts[key] = "fail" if bad_targets else "ok"
        unknown = calls_by.get(key, set()) - table_by.get(r[1], set())
        methods[key] = "fail" if unknown else "ok"
        _PRELUDE_ROWS[key] = (steps, targets_by.get(key, set()), provides,
                              calls_by.get(key, set()))

    ir_disjoint, ir_kept = _ir_reference(mrows, jrrows)
    # CARD rows (item 260, issue #2743), recomputed from the CT nodes with
    # the reference fold `_card_fold`: the verdict is `ok` exactly when the
    # model's count over the exported command equals the number the checker
    # reported on its CR row. This is the same comparison the Lean decider
    # (`RevLOracle.cardRowB`) makes from the same rows; a tree that cannot be
    # rebuilt, or a count that differs, is a `fail`.
    card_nodes: dict = {}
    card_claims: dict = {}
    for r in rows:
        if not r:
            continue
        if r[0] == "CT" and len(r) == 8:
            try:
                node_id = int(r[4])
            except ValueError:
                continue
            card_nodes.setdefault((r[1], r[2], r[3]), {})[node_id] = r[5:]
        elif r[0] == "CR" and len(r) == 6:
            try:
                card_claims[(r[1], r[2], r[3])] = (int(r[4]), int(r[5]))
            except ValueError:
                continue
    cards: dict[tuple[str, str, str], str] = {}
    for key, (root, claimed) in card_claims.items():
        tree = _card_from_rows(card_nodes.get(key) or {}, root)
        cards[key] = ("ok" if tree is not None and _card_fold(tree) == claimed
                      else "fail")

    return Verdicts(files, comps, providers, spawns, refused, dispositions,
                    recoveries, confinements, g8surface, g5reg, a9,
                    configs, a2, deferred, approvals, bindings, access,
                    async_sites, async_sigs, preludes, intercepts, methods,
                    places, model_reach, councils, g9, retain, inv, sw, a5,
                    gc, g1cov, g1scope, g1class, ev, ir_disjoint, ir_kept, splits,
                    cards, acquire_pos)


#: What the REFERENCE decided for each config field, for the CD row's
#: non-vacuity ratchet: (verdict, the forms its type reached). Filled by
#: `reference_from_tsv`, read by `config_coverage`. Evidence that the row
#: BITES, not a claim either side makes — so it is kept beside the compared
#: verdict rather than inside it, the same way `_CONFINEMENTS` is.
_CONFIG_FIELDS: dict = {}


def config_coverage() -> list[str]:
    """The non-vacuity ratchet for the `CD` row (G4 config-is-data, 1161).

    Every config field in the corpus belongs to a file somebody wrote to
    compile, so a row that only ever said `ok` would agree over nothing — the
    same vacuity `attenuation_coverage` and `confinement_coverage` guard. This
    states, and enforces, that the corpus exercises BOTH verdicts, and that the
    admitting side is not trivial either: an `ok` over an empty node list would
    certify nothing about the walk."""
    findings: list[str] = []
    if not _CONFIG_FIELDS:
        return ["config coverage: no CD rows at all — the row is vacuous"]
    admitted = [k for k, (v, _f) in _CONFIG_FIELDS.items() if v == "ok"]
    refused = [k for k, (v, _f) in _CONFIG_FIELDS.items() if v == "fail"]
    nonempty = [k for k, (v, f) in _CONFIG_FIELDS.items() if v == "ok" and f]
    if not refused:
        findings.append("config coverage: NO refused config field — the CD "
                        "row would agree vacuously")
    if not nonempty:
        findings.append("config coverage: NO admitted config field whose type "
                        "reaches a node — the walk is never exercised")
    if not findings:
        forms = sorted({f for _v, fs in _CONFIG_FIELDS.values() for f in fs})
        print(f"config coverage: {len(_CONFIG_FIELDS)} config fields, "
              f"{len(admitted)} data / {len(refused)} refused; "
              f"forms={','.join(forms)}")
    return findings



#: What the REFERENCE computed for each A9 row, for the non-vacuity ratchet:
#: (every block declared, every declared key installed, block count, routed
#: count). Filled by `reference_from_tsv`; read by `a9_coverage`. Evidence the
#: row BITES, not a claim either side makes.
_A9_ROWS: dict = {}


def a9_coverage() -> list[str]:
    """The non-vacuity ratchet for the `A9` row (issues 1167 / #1172).

    Same discipline as `confinement_coverage`: a row every corpus component
    satisfies certifies nothing. So the corpus must carry every verdict the
    rule can give, on the reference's own computation:

      * some component installs at least one block and is admitted — the
        `ok` that is a real check in direction 1;
      * some component installs a block whose key the clause never declared
        — the refused shape of direction 1
        (`examples/rejections/a9_provide_key_not_declared.rvl`);
      * some component declares a key that no block and no route installs,
        with every block it does install declared — the refused shape of
        direction 2 ALONE (`examples/rejections/a9_provides_without_block.rvl`);
      * some component is admitted with a ROUTED key — the exemption
        exercised (`tests/formal_corpus/a9_routes_installs_key.rvl`), without
        which the `PR` fact could be dropped and nothing would move.

    Returns findings, which the caller treats as gate failures.
    """
    admitted = undeclared = uninstalled = routed = None
    for key, (blocks_ok, declared_ok, n_blocks, n_routed) in _A9_ROWS.items():
        ok = blocks_ok and declared_ok
        if ok and n_blocks > 0:
            admitted = admitted or key
        if not blocks_ok:
            undeclared = undeclared or key
        # Direction 2 ALONE: the first fixture fails both directions (its
        # `skin1` is declared and uninstalled too) and must not stand in for
        # the shape whose only defect is a declared key nothing installs.
        if blocks_ok and not declared_ok:
            uninstalled = uninstalled or key
        if ok and n_routed > 0:
            routed = routed or key
    findings: list[str] = []
    for label, witness in (
            ("a component installing a block under a declared key", admitted),
            ("a component installing a block the clause never declared",
             undeclared),
            ("a component declaring a key nothing installs", uninstalled),
            ("a component admitted with a routed key and no block", routed)):
        if witness is None:
            findings.append(f"a9 coverage: NO witness of {label} — "
                            "the A9 row would agree vacuously")
    if not findings:
        print(f"a9 coverage: {len(_A9_ROWS)} declaring/installing components; "
              f"admitted={admitted} undeclared={undeclared} "
              f"uninstalled={uninstalled} routed={routed}")
    return findings


# The buckets that are GATE FAILURES, not findings (item 418 step 7).
#
# The `missed-*` half is the DANGEROUS direction: the real checker REFUSES a
# file and the model sees nothing wrong with it, so the model is weaker than
# what revl enforces and the "the model agrees with the checker" claim would
# be false. `missed-A9` (issues 1167 / #1172) is that direction for the
# provide-block rule, `missed-A2` (issue 1166) for the A2 ordering rule, and
# `missed-G5` (issue #1169 F4) for a teardown crossing the `Prog` CAN resolve.
#
# `formal-strict` and `formal-found-other` were informational until issue
# #1169, and that is how three files sat in them for a year: agreement failed
# loudly, strictness did not, so nobody read them. They are the OTHER
# direction — the model refusing what revl accepts (`formal-strict`), or
# refusing a file revl refuses for a different reason (`formal-found-other`) —
# and that direction is not harmless: a model stricter than the checker is a
# model of a different language, and every theorem proved over it is proved
# about that other language. Both are 0 on the corpus, so both are fatal; a
# genuine fragment gap has `out-of-fragment*` to land in, which is the bucket
# that says "the model has no fact here" rather than "the model disagrees".
#
# `missed-G9-coverage` (issue #2108) is the coverage half of G9 in that same
# DANGEROUS direction: the body has a scope or a statement the walk never
# visited, so the checker's search was weaker than the body it was searching.
# `missed-G9-coverage-observation` is NOT that finding and is kept apart from
# it on purpose. It fires when the parse gives a component scopes and the
# recorder that observes the walk captured none — the seam this harness pins
# (`revl.taint._FlowChecker` subclassed by `_GCRecorder`, entered through
# `revl.taint._walk_component_methods`) having moved or been renamed. Those
# two read the same way in a `GC` verdict, because a walk nobody observed and
# a walk that visited nothing both leave the body's scopes uncovered; folding
# them together would let a broken instrument read as a coverage regression,
# or let a real regression hide behind "the harness went blind".
FATAL_BUCKETS = ("missed-G1", "missed-G4", "missed-G2", "missed-G5",
                 "missed-G6", "missed-A1", "missed-A6", "missed-A9",
                 "missed-A2", "missed-prelude", "missed-intercept",
                 "missed-G-MODEL-PLACE", "missed-G-COUNCIL-SPLIT", "missed-G9",
                 "missed-G-RETAIN", "missed-G9-coverage",
                 "missed-G9-coverage-observation",
                 "missed-G1-coverage", "missed-G1-coverage-observation",
                 "formal-strict", "formal-found-other")


def checker_code(rel: str) -> tuple[str, str]:
    """The shipped checker's verdict on one corpus file: `("accept", "")`, or
    the refusal's `(code, category)`.

    Asked through `compile_files`, the path `revl check` and every other CLI
    verb take, so a `use "stdlib/http.rvl"` resolves against the file's own
    directory and the search path. `compile_source(text, rel)` reads a bare
    string and refuses ANY `use` before checking a thing (`REVL`: "`use`
    declarations need `modules=` ... or compile_files"), so a use-bearing
    file was filed under a refusal that says nothing about its composition,
    and whatever the model said about it sank into `formal-found-other`
    (#1169 F1). The same door resolves an extern body file, a `ref` and an
    `asset`, which the bare-string door refuses for the same reason."""
    try:
        compile_files([str(REPO / rel)])
        return "accept", ""
    except RevlError as e:
        info = classify(e)
        return (info.get("code") or "UNCODED"), (info.get("category") or "")


#: The last `checker_alignment` run's buckets and per-bucket file lists, for
#: the STATUS.md renderer. Filled by `checker_alignment`, read by
#: `status_block`: the document's numbers are this run's own output, never a
#: second count.
_ALIGN: dict[str, int] = {}
_ALIGN_SAMPLES: dict[str, list[str]] = {}
#: `rel -> "U5" | "G"`, which witness carried a file into `agree-G5`.
_G5_WITNESS: dict[str, str] = {}
#: The last run's files whose checker walk COVERS their bodies (issue #2108).
#: Deliberately NOT a bucket: see the arm at the end of `checker_alignment`.
_GC_COVERED: list[str] = []


def g5_files_the_prog_resolves(tsv) -> set[str]:
    """Corpus files carrying an effect statement whose `undo` the model's
    `Prog` can RESOLVE, for the G5 arm of `checker_alignment`.

    G5 is stated over a `Prog` — the extern table plus the fn call graph — so
    the U5 row can only count a teardown crossing it reaches through a NAMED
    fn or extern. An `undo store.drop()` (a host receiver) and an `undo
    f(key)` through a function-typed parameter leave the `Prog` at the first
    hop: the fold has no declaration to follow and counts nothing. (A
    dispatched `let`-bound arrow, a passed emitting fn and a service
    operation read off a spawn handle no longer do: `inverse_reach_heads`
    adds what they reach to the inverse heads, issue #1792.) A zero there is the model having no fact, not the
    model disagreeing, and filing it as `missed-G5` would red the gate over a
    documented fragment boundary.

    A statement is resolvable when some inverse head is a declared fn or
    extern AND its whole transitive callee closure is declared too — exactly
    the condition under which `_prog_reach`'s answer is a judgment rather than
    a fail-open default. A file is resolvable when ANY of its effect
    statements is, so a clean `undo store.drop()` beside a real
    `undo wrap(...)` does not exempt the file.

    Empty `tsv` (the no-toolchain tests call `checker_alignment` with the
    verdicts alone) means no `Prog` facts at all, hence nothing resolvable —
    the fail-closed reading for a caller that supplied no program."""
    rows = [r.split("\t") for r in tsv]
    externs: dict[str, dict[str, tuple[str, list[str]]]] = {}
    fns: dict[str, dict[str, list[str]]] = {}
    for r in rows:
        if r[0] == "EX" and len(r) >= 7:
            externs.setdefault(r[1], {})[r[2]] = (
                r[3], [c for c in r[6].split(",") if c])
        elif r[0] == "FN" and len(r) >= 5:
            fns.setdefault(r[1], {})[r[2]] = [c for c in r[3].split(",") if c]
    resolved: set[str] = set()
    cache: dict[str, tuple[dict[str, set[str]], set[str]]] = {}
    for r in rows:
        if r[0] != "I" or len(r) < 7 or r[4] != "effect" or r[1] in resolved:
            continue
        rel = r[1]
        if rel not in cache:
            _caps, _crosses, names = _prog_reach(externs.get(rel, {}),
                                                 fns.get(rel, {}))
            cache[rel] = (names, set(externs.get(rel, {})) | set(fns.get(rel, {})))
        names, declared = cache[rel]
        for h in (x for x in r[6].split(",") if x):
            if h in names and names[h] <= declared:
                resolved.add(rel)
                break
    return resolved


def checker_alignment(file_facts: dict, componentless: list[str],
                      v: Verdicts, tsv=(), refusals=()) -> list[str]:
    """Compile each file with the real checker and compare refusal codes
    against the formal verdicts. Returns the fatal-bucket findings.

    Requirement CLOSURE (and hence linkability, which subsumes it) is
    deliberately NOT part of `formal_clean`. `checker_code` type-checks
    and links ONE file: a requirement no in-file component provides is
    resolved against the rest of the composition at `revl link` time, and
    `lower._link` reports nothing for it. Reading the V row's `closed`
    column as a checker-visible refusal made 32 files look like the model
    being stricter than the checker when the model was answering a
    different question. `disjoint` and `link` ARE checker-visible (G2
    provision conflict, G3 self-provision and cycles) and are compared."""
    align: dict[str, int] = {}
    samples: dict[str, list[str]] = {}
    _ALIGN.clear()
    _ALIGN_SAMPLES.clear()
    _G5_WITNESS.clear()
    _GC_COVERED.clear()
    _G1_COVERED.clear()
    g5_resolved = g5_files_the_prog_resolves(tsv)

    def record(key: str, rel: str) -> None:
        align[key] = align.get(key, 0) + 1
        samples.setdefault(key, []).append(rel)

    # The model covers ALL THREE G4 rules now. The MARKER rule — a classified
    # statement's marker presence against the interface's declared emission,
    # over crossings resolved to a (service, method) — is `Oracle.g4OK`. The
    # ACQUIRE rule — a HOST acquire verb (`Pool.open`) legal only as the
    # acquisition of an `effect … undo …` bracket, where its release is
    # registered — is `Oracle.hostAcquireOK` over the `HA` position facts
    # (issue 334). The CONFIG-IS-DATA rule — a config field's declared type
    # must be built, transitively, out of data, so it can carry neither a live
    # callable nor a capability (item 378) — is `Oracle.configDataOK` over the
    # `CN` type-shape facts (issue 1161); it is the one G4 rule that judges a
    # declaration rather than a body, which is why it needed facts of a new
    # kind rather than a case in an existing rule. The APPROVAL FLOOR — a
    # marked crossing of an approval-required capability token carries a
    # covering `with` edge (item 246) — is `RevL.G4Approval.crossingB` over the
    # `AR`/`AX`/`AE` facts, one `AP` row per crossing (issue #1455). It was a
    # ratcheted `out-of-fragment-approval` bucket until then.
    # So a G4 refusal is fatal in EVERY category again: there is
    # no out-of-fragment exemption. The two G4-coded refusals the model still
    # cannot see — `g4_missing_undo.rvl` and `v2_extern_acquire_no_undo.rvl` —
    # never reach this loop: one is refused at PARSE and one declares no
    # component, so both are reported by the no-manifest census below, not
    # bucketed here.

    for rel in file_facts:
        comp_rows = [(k, x) for k, x in v.comps.items() if k[0] == rel]
        prov_rows = [(k, x) for k, x in v.providers.items() if k[0] == rel]
        spawn_rows = [(k, x) for k, x in v.spawns.items() if k[0] == rel]
        a9_rows = [(k, x) for k, x in v.a9.items() if k[0] == rel]

        # The CD row is the third rule under the G4 guarantee (issue 1161), so
        # it joins the two crossing rules in BOTH directions: it can clear a
        # G4 refusal the model would otherwise have missed, and a CD failure
        # over a file the checker accepts is `formal-strict` like any other.
        cfg_rows = [(k, x) for k, x in v.configs.items() if k[0] == rel]
        # The AP row is the approval floor (issue #1455), the fourth rule the
        # checker reports under G4 (category `approval`), so it joins the
        # fold the same way.
        ap_rows = [(k, x) for k, x in v.approvals.items() if k[0] == rel]
        # The BU row is G6 binding uniqueness (issue #1812): checker-visible
        # in both directions, like A2.
        bu_fail = any(x == "fail" for k, x in v.bindings.items() if k[0] == rel)
        # The G1 row is declared access (issue #1807), checker-visible both ways.
        g1_fail = any(x == "fail" for k, x in v.access.items() if k[0] == rel)
        # The A1 rows are async colour (issue #1808): checker-visible both ways.
        pl_fail = any(x == "fail" for k, x in v.preludes.items() if k[0] == rel)
        mp_fail = any(x == "fail" for k, x in v.places.items() if k[0] == rel)
        ma_fail = any(x == "fail" for k, x in v.model_reach.items() if k[0] == rel)
        cv_fail = any(x == "fail" for k, x in v.councils.items() if k[0] == rel)
        ic_fail = any(x == "fail" for k, x in v.intercepts.items() if k[0] == rel)
        ms_fail = any(x == "fail" for k, x in v.methods.items() if k[0] == rel)
        # The TAINT row (G9 / G-SECRET-FLOW, issue #1811 group 2), keyed by the
        # file alone: a compile stops at its first refusal, so at most one
        # taint row per file is ever exported.
        g9_fail = v.g9.get(rel) == "fail"
        # The RETAIN row (G-RETAIN, issue #1811 group 3), keyed by the file
        # alone for the same reason: at most one retention row per file.
        rt_fail = v.retain.get(rel) == "fail"
        # The INV row (G4 inverse, issue #2097), keyed by the file alone for
        # the same reason: at most one inverse row per file.
        inv_fail = v.inv.get(rel) == "fail"
        # The SW rows (witnessed-extern site `undo`, issue #2098), keyed by
        # (file, comp, site index): a file may hold several witnessed sites
        # and the rule is stated per site, so any failing site on this file
        # is this file's `sw_fail`.
        sw_fail = any(x == "fail" for k, x in v.sw.items() if k[0] == rel)
        # The A5 rows (compensation accompanies an emission, issue #2114),
        # keyed by (file, extern, declared capability token): one extern may
        # declare several computer-use capabilities and the rule is stated at
        # each, so any failing token on this file is this file's `a5_fail`.
        # ONLY the admitted direction can reach here — the violating shape is
        # refused AT PARSE, so it has no facts and is bucketed by the second
        # pass below. This half is what makes a `compensatable` declaration
        # that fills its `compensate` slot an `agree-accept` rather than an
        # unchecked claim.
        a5_fail = any(x == "fail" for k, x in v.a5.items() if k[0] == rel)
        a1_fail = any(x == "fail" for k, x in v.async_sites.items()
                      if k[0] == rel) or any(
            x == "fail" for k, x in v.async_sigs.items() if k[0] == rel)
        g4_rows = comp_rows + prov_rows + spawn_rows + cfg_rows + ap_rows
        # The A2 row (issue 1166) is checker-visible: `lower._dispatch_action`
        # refuses the shape with code A2, so a model `fail` on an accepted
        # file is `formal-strict` and a checker A2 with the row `ok` is the
        # fatal `missed-A2`.
        a2_rows = [(k, x) for k, x in v.a2.items() if k[0] == rel]
        vrow = v.files.get(rel, ("ok", "ok", "ok"))
        # The DF row is the fourth rule under the G4 guarantee (issue #1742):
        # a DF failure clears a G4 `deferred` refusal, and a DF failure over
        # a file the checker accepts is `formal-strict` like any other.
        df_fail = v.deferred.get(rel, "ok") == "fail"
        # The EV row is a fifth rule under G4 (issues #2842 and #2834), read
        # the same way: an EV failure clears a G4 `emission-value` refusal,
        # and one over an accepted file is `formal-strict`.
        ev_fail = v.ev.get(rel, "ok") == "fail"
        # The GAQ row is a sixth rule under G4 (issue #3838): a GAQ failure
        # clears a G4 `acquire` refusal that carries the acquire-position
        # sentence, and one over an accepted file is `formal-strict`.
        aq_fail = v.acquire_pos.get(rel, "ok") == "fail"
        formal_clean = vrow[0] == "ok" and vrow[2] == "ok" and all(
            x == "ok" for _, x in g4_rows + a9_rows + a2_rows) \
            and not df_fail and not ev_fail and not aq_fail \
            and not bu_fail and not g1_fail and not a1_fail \
            and not pl_fail and not ic_fail and not ms_fail \
            and not mp_fail and not ma_fail and not cv_fail and not g9_fail \
            and not rt_fail and not inv_fail and not sw_fail \
            and not a5_fail
        a2_found = any(x == "fail" for _, x in a2_rows)
        raw_found = any(x == "fail" for _, x in g4_rows)

        code, category = checker_code(rel)
        if code == "accept":
            # `formal-strict`: the checker ACCEPTS the file but the shaped
            # model does not — the model is stricter than the fragment it
            # covers, which is a finding to chase, not a licence to relax it.
            record("agree-accept" if formal_clean else "formal-strict", rel)
        elif code == "G4" and category == "deferred":
            # The deferred-position rule (item 400, issue #1457, `lower.
            # _deferred_value_refusal` and its call arms) is the model's
            # `RevL.G4Deferred` over the `DR` position facts, decided as the
            # `DF` row (issue #1742). It asks WHERE a `deferred` emission
            # extern is reached, not whether a crossing is marked, so it is
            # the DF row that must see it: a checker refusal the row does not
            # fail is the model being weaker than revl, and fatal.
            record("agree-G4" if df_fail else "missed-G4", rel)
        elif code == "G4" and category == "emission-value":
            # The emission value rule (issues #2842 and #2834, `lower.
            # _emission_value_refusal` and `_emission_arrow_refusal`) is the
            # model's `RevL.G4EmissionValue` over the `EVR` position facts,
            # decided as the `EV` row. It asks WHERE an emission (or a `fn`
            # reaching one) is reached, not whether a call is marked: a
            # checker refusal the row does not fail is the model being
            # weaker than revl, and fatal.
            record("agree-G4" if ev_fail else "missed-G4", rel)
        elif code == "G4" and category == "inverse":
            # The release rules (issue #1859, `lower._check_site_release`: the
            # host family's release, and an `extern acquire`'s declared
            # inverse) and the provide-method write inverse rule (issue #1945,
            # `lower._method_effect_inverse`) carry the G4 code. None is the
            # marker rule the `G` row states: each asks whether a bracket's
            # `undo` is the inverse its acquisition owns — the family's release
            # on the bound handle, an `extern acquire`'s DECLARED inverse on
            # the handle it bound, a host write's inverse on the same handle
            # and key. That is a third rule under G4 and it is now MODELLED by
            # the `INV` row (`RevL.G4Inverse`, issue #2097): the arm is read
            # off the checker's own refusal sentence, the acquisition and the
            # demanded spelling likewise, and `rowB` decides whether the site
            # IS the demanded spelling. A row that says `fail` (VIOLATED)
            # explains the refusal; a row that says `ok` over a refusal is the
            # model being weaker than revl, and fatal.
            record("agree-G4" if inv_fail else "missed-G4", rel)
        elif code == "G4" and category == "reversibility":
            # Compensation accompanies an emission (A5, issue #2114):
            # `ui_family.teardown_refusal` is called from `parser.py` at
            # EXTERN-DECLARATION time, so this refusal is raised at PARSE and
            # a document carrying it has no facts at all — which is why the
            # `A5` rows are assembled from the export for the admitted
            # direction and from this refusal's own sentence for the
            # violating one. A file can only reach this arm if it parsed AND
            # the checker refused it here, which the call site makes
            # impossible; kept so that a future call site that moves the
            # check off the parser is bucketed rather than silently dropped.
            record("agree-G4" if a5_fail else "missed-G4", rel)
        elif code == "G4" and category == "witnessed":
            # The witnessed-extern site-`undo` rule (issue #2098,
            # `lower._lower_effect_step`): a site whose acquisition head
            # names a `witnessed` extern may not spell a site `undo` — the
            # extern already declares its inverse, and the teardown
            # accumulator registers it on the `Ok` branch. The rule is
            # decided per site by the `SW` rows (`RevLOracle.swRowB`), so a
            # refusal the rows see is `agree-G4` and a refusal the rows
            # admit is the model being weaker, and fatal.
            record("agree-G4" if sw_fail else "missed-G4", rel)
        elif code == "G4" and category == "acquire" \
                and ACQUIRE_POSITION_MESSAGE in checker_message(rel):
            # The acquire-position rule (issue #3838, `lower._do_registering`):
            # a let-effect bind inside a provide-method body acquires only
            # `spawn`, a result-declared host verb or a `witnessed` extern;
            # anything else is refused with this sentence. The rule is
            # decided per site by the `GAP` rows (`RevL.G4AcquirePosition`),
            # so a refusal the rows see is `agree-G4` and a refusal the rows
            # admit is the model being weaker, and fatal. Keyed on the
            # sentence as well as the category, because `G4`/`acquire` also
            # carries the host-acquire rule and the value/call twins of this
            # rule, which other rows decide and which fall through.
            record("agree-G4" if aq_fail else "missed-G4", rel)
        elif code == "G4":
            record("agree-G4" if raw_found else "missed-G4", rel)
        elif code in ("G2", "G3"):
            manifest_fail = vrow[0] == "fail" or vrow[2] == "fail"
            record(f"agree-{code}" if manifest_fail else f"missed-{code}", rel)
        elif code == "A9":
            # The A9 row is the model's `a9B` over the component's clause,
            # installed blocks and routes (issues 1167 / #1172): a checker A9
            # refusal the row does not see is the model being weaker than
            # what revl enforces, and fatal.
            a9_fail = any(x == "fail" for _, x in a9_rows)
            record("agree-A9" if a9_fail else "missed-A9", rel)
        elif code == "A2":
            record("agree-A2" if a2_found else "missed-A2", rel)
        elif code == "G5":
            # G5 (issue #1169 F4). The model sees a teardown crossing two
            # ways, and the bucket says WHICH: the `U5` row counting a
            # registration (the row the G5 guarantee is stated over), or the
            # `G` row refusing the component outright — `undo w.task.run(...)`
            # is an unmarked call to an `emission` method, so the marker rule
            # reaches the same file by a different door.
            u5_rows = [x for k, x in v.g5reg.items() if k[0] == rel]
            comp_fail = any(x == "fail" for _, x in comp_rows)
            if any(isinstance(x, int) and x > 0 for x in u5_rows):
                record("agree-G5", rel)
                _G5_WITNESS[rel] = "U5"
            elif comp_fail:
                record("agree-G5", rel)
                _G5_WITNESS[rel] = "G"
            elif rel not in g5_resolved:
                # Every `undo` in the file leaves the `Prog` at the first hop
                # (a host receiver, or a call through a function-typed
                # parameter), so the U5 row has no declaration to follow and
                # its zero is an absence of fact. Named in full below, never
                # counted silently.
                record("out-of-fragment-G5" if formal_clean
                       else "formal-found-other", rel)
            else:
                # The `undo` resolves inside the `Prog` and the fold still
                # counted nothing: that IS the model being weaker than the
                # checker, and fatal.
                record("missed-G5", rel)
        elif code == "A1" and A1_ARROW_MESSAGE not in checker_message(rel):
            # Async colour (issue #1808): the `A1` rows decide
            # `RevL.A1Async` per site, so an A1 refusal the rows admit is the
            # model being weaker, and fatal. The arrow-type refusal is not
            # this rule (the model has no arrow types) and falls through.
            record("agree-A1" if a1_fail else "missed-A1", rel)
        elif code == "REVL" and A1_SIGNATURE_MESSAGE in checker_message(rel):
            # The uncoded signature-colour refusal, decided by the `A1S` row.
            record("agree-A1" if a1_fail else "missed-A1", rel)
        elif code == "G-MODEL-PLACE" and category == "model-placement" \
                and MODEL_PLACE_MESSAGE in checker_message(rel):
            # Model placement (issue #1811): a confidentiality origin placed
            # off the device, decided by the `MPV` row.
            record("agree-G-MODEL-PLACE" if mp_fail else "missed-G-MODEL-PLACE",
                   rel)
        elif code == "G-MODEL-PLACE" and category == "capability-attenuation":
            # Model reach (issue #1811, item 519), decided by the `MAV` row.
            record("agree-G-MODEL-PLACE" if ma_fail else "missed-G-MODEL-PLACE",
                   rel)
        elif code == "G-COUNCIL-SPLIT" and category == "model-council" \
                and MODEL_COUNCIL_MESSAGE in checker_message(rel):
            # The tie policy (issue #1811): a council that admits when its
            # members disagree, decided by the `CTV` row.
            record("agree-G-COUNCIL-SPLIT" if cv_fail
                   else "missed-G-COUNCIL-SPLIT", rel)
        elif code in TAINT_CODES and category == TAINT_CODES[code]:
            # G9 / G-SECRET-FLOW (issue #1811 group 2), decided by the `TAINT`
            # row: the rule at the sink class and label of the walk the checker
            # DISCOVERED. The row is the rule on the corpus, NOT a statement
            # about the checker's coverage of the walk — a tainting path
            # `taint.py` never propagates to is a path no row assembled from
            # the checker's output can see. Matched on the CATEGORY as well as
            # the code, because `G9` also carries the `taint-declassify`
            # refusal and `G-SECRET` the `taint-secret` one: two other rules
            # this row does not state, both of which fall through to
            # `out-of-fragment`.
            record("agree-G9" if g9_fail else "missed-G9", rel)
        elif code in GRETAIN_CODES and category == GRETAIN_CODES[code] \
                and GRETAIN_FLOW_RE.search(checker_message(rel)):
            # G-RETAIN (issue #1811 group 3), decided by the `RETAIN` row: the
            # rule at the persistence scope, the sink and the walk the checker
            # DISCOVERED, at the instant the checker COMPARED. The row is the
            # rule on the corpus, NOT a statement about the checker's coverage
            # of the walk — a retained path `taint.py` never propagates to is a
            # path no row assembled from the checker's output can see — and NOT
            # a statement that the checker's walk is proved: that obligation is
            # still unclaimed for RETAIN, and it is NOT roadmap item 418 step
            # 9 — that step's "after an operational semantics exists" is the
            # precondition for stating it. Issue #2108 discharged it for the G9
            # walk alone. Matched on the CATEGORY as
            # well as the code, and on the FLOW-LEVEL sentence, because
            # `G-RETAIN` also carries the declaration-level refusal
            # (`taint._refuse_retention_declaration`), a different judgment
            # needing no flow at all, which falls through to `out-of-fragment`.
            record("agree-G-RETAIN" if rt_fail else "missed-G-RETAIN", rel)
        elif code == "A6" and METHOD_MESSAGE in checker_message(rel):
            # Method in service (issue #1809), the call-site half of A6.
            record("agree-A6" if ms_fail else "missed-A6", rel)
        elif code == "REVL" and PRELUDE_MESSAGE in checker_message(rel):
            # Prelude ordering (issue #1809), an uncoded refusal.
            record("agree-prelude" if pl_fail else "missed-prelude", rel)
        elif code == "REVL" and INTERCEPT_MESSAGE in checker_message(rel):
            # Intercept target (issue #1809), an uncoded refusal.
            record("agree-intercept" if ic_fail else "missed-intercept", rel)
        elif code == "G1":
            # Declared access (issue #1807): the `G1` row decides
            # `RevL.G1Access` over the component's access roots, so a G1
            # refusal the row admits is the model being weaker, and fatal.
            record("agree-G1" if g1_fail else "missed-G1", rel)
        elif code == "G6":
            # DELIBERATELY not an `agree-G6` on a `C` row fail, which is what
            # issue #1169 F4 proposed. revl's G6 is "purity outside effect
            # forms" and the duplicate-binding refusal (`diagnostics.py`); the
            # model's `C` row is the issue-276 CONFINEMENT surface
            # (`Oracle.confinedB`: every statement head root is a declared
            # require local or require-held binding). They are different
            # judgments about different things, and the `C` row `fail`s on a
            # hundred-odd corpus files the checker ACCEPTS — a host root like
            # `Map.new` is not a declared require, and STATUS.md says so. An
            # agreement keyed on it could not fail, which is the informational
            # bucket this issue is about, one level down. The model states no
            # rule about purity outside an effect form, so a G6 PURITY refusal
            # is honestly outside its fragment.
            #
            # The duplicate-binding refusal (category `binding`) IS modelled
            # since issue #1812: the `BU` row decides `RevL.G6Binding` over
            # each scope's bindings, so a binding refusal the row admits is
            # the model being weaker than the checker, and fatal.
            if category == "binding":
                record("agree-G6" if bu_fail else "missed-G6", rel)
            else:
                record("out-of-fragment-G6" if formal_clean
                       else "formal-found-other", rel)
        elif out_of_scope(code, checker_message(rel)):
            # Out of scope BY KIND (issue #1810): a type-checker refusal, or
            # name resolution of declarations and of the lifecycle test DSL.
            # Modelling them buys no guarantee, so they are not holes and are
            # not ratcheted; keeping them apart is what makes
            # `out-of-fragment` mean unbuilt work.
            record("out-of-scope" if formal_clean else "formal-found-other",
                   rel)
        else:
            record("out-of-fragment" if formal_clean else "formal-found-other",
                   rel)

        # G9 COVERAGE (issue #2108). A `fail` here is the checker's walk
        # having SKIPPED a scope or a statement the body has, which is the
        # bug class this row exists for (`_walk_component_methods` used to
        # skip activation bodies entirely), so it is fatal on its own bucket.
        #
        # An UNOBSERVED walk takes the OTHER bucket and never this one. The
        # recorder captures nothing when `_FlowChecker` stops being the
        # `enforce=True` class the seam wraps, or when the walk moves off
        # `_walk_component_methods`; the export then carries the body's
        # `GB`/`GP` rows with no `GW` rows, and the oracle reports `fail`
        # for every scope it can name. That is the harness having gone
        # blind, not the checker having skipped a statement, and folding the
        # two together would let a broken seam read as a coverage regression
        # (or, worse, hide one behind the other). `_GC_UNOBSERVED` is the
        # files where the parse says a scope exists and the recorder saw
        # none, so those files are claimed by the observation bucket alone.
        #
        # The AGREEMENT is NOT a bucket, and is counted apart from the list
        # above. A file's chain bucket already says what the checker and the
        # model agree the file IS; coverage says, independently, whether the
        # checker's walk of its bodies is COMPLETE. Both readings are of the
        # same file, so recording the agreement as a bucket would give one
        # file two of them: that breaks the one-bucket-per-file map the fatal
        # list, the ratchets and the alignment tests read, and makes the
        # census's "files bucketed" total read 566 for a 551-file corpus. The
        # two DISAGREEMENTS above ARE buckets — each is a finding about the
        # checker, and a fatal bucket has to name its files.
        if rel in _GC_UNOBSERVED:
            record("missed-G9-coverage-observation", rel)
        elif any(x == "fail" for k, x in v.gc.items() if k[0] == rel):
            record("missed-G9-coverage", rel)
        elif any(k[0] == rel for k in v.gc):
            _GC_COVERED.append(rel)

        # G1 DECLARED-ACCESS COVERAGE (issue #2744), on the same axis and with
        # the same split. A `fail` here is the lowering walk having SKIPPED a
        # scope or a statement the body has (or seeded a scope a different
        # parameter set than it declares): G1's name resolution never visited
        # it, so its undeclared reads were never refused. That is fatal on its
        # own bucket. An UNOBSERVED walk takes the other bucket and never this
        # one: when the parse gives a component scopes and the recorder
        # captured none of it, the harness is blind for that whole component,
        # and folding that into a coverage disagreement would let a fully
        # broken seam read as a checker regression. The split is only
        # component-level: a seam that stops firing for ONE call site while the
        # other still records cannot be told apart from a checker that skipped
        # that call site, so it lands here as a coverage disagreement; the
        # ratchet's per-seam census names a wholly dead call site as an
        # instrument failure. The AGREEMENT is again a second axis, not a
        # bucket.
        if rel in _G1_UNOBSERVED:
            record("missed-G1-coverage-observation", rel)
        elif any(x == "fail" for k, x in v.g1cov.items() if k[0] == rel):
            record("missed-G1-coverage", rel)
        elif any(k[0] == rel for k in v.g1cov):
            _G1_COVERED.append(rel)

    # Files with no composition to model, and files revl refused at parse:
    # named, not omitted. Neither carries a computed verdict, so neither can
    # agree or disagree with the model — but the code the checker gives them
    # is reported, which is how `g1_template_undeclared.rvl` (a G1 the model
    # never sees) and `g4_missing_undo.rvl` (the shape G4 forbids) stop being
    # invisible.
    nm_codes: dict[str, list[str]] = {}
    for rel in componentless:
        nm_codes.setdefault(checker_code(rel)[0], []).append(rel)

    # PARSE-REFUSED files carrying the A5 refusal (issue #2114). The
    # compensation obligation is raised at extern-DECLARATION time, so the
    # only document that can violate it is one the parser never finishes:
    # such a file has no facts, so no arm of the loop above can see it, and
    # leaving it to the `REFUSED-AT-PARSE` census would leave A5's violating
    # direction unratcheted — which is the whole defect the issue names.
    #
    # The refusal is matched on the checker's REPORTED code AND category, so
    # `g4_missing_undo.rvl` and the two `g4_effect_no_undo_*` fixtures (both
    # `G4`/`guarantee`, other rules under the same code) are untouched. A
    # refusal the `A5` rows see is `agree-G4`; a refusal they admit is the
    # model being weaker than revl, and fatal, exactly as in the loop above.
    #
    # Scoped to the REFUSALS THE CALLER NAMES, and not to `v.refused`, for
    # the reason `test_the_alignment_arms_do_not_run_the_ratchet` gives: a
    # bucket is a statement about the files the caller asked about.
    # `v.refused` is the whole corpus, so scanning it here made every
    # one-file test in the suite carry the two A5 fixtures' `agree-G4` and
    # read a bucket it never modelled. `componentless` is the wrong scope
    # for the same reason in the other direction: a file the parser refused
    # has no component, but the census keeps parse refusals in their OWN
    # list, so `componentless` holds none of them and scoping here would
    # drop the A5 refusals from the gate's view entirely. The caller that
    # models the whole corpus passes `census["refusals"]`; a caller that
    # models no parse refusal passes nothing and sees nothing.
    for rel in refusals:
        code, category = checker_code(rel)
        if code != "G4" or category != "reversibility":
            continue
        a5_fail = any(x == "fail" for k, x in v.a5.items() if k[0] == rel)
        record("agree-G4" if a5_fail else "missed-G4", rel)

    _ALIGN.update(align)
    _ALIGN_SAMPLES.update(samples)

    total = sum(align.values())
    # `total` is the sum of the buckets, and the A5 arm buckets PARSE
    # refusals (they have no facts to model but the row still has a verdict
    # for them), so it is not the census's "modeled" count. Say what it is.
    #
    # It stays exact at one bucket per file because the G9 coverage axis
    # below is NOT a bucket (issue #2108): a coverage agreement is a second
    # reading of a file the chain above already bucketed, so counting it here
    # would report 566 files bucketed for a 551-file corpus.
    print(f"checker alignment ({total} files bucketed; every disagreeing "
          f"bucket is FATAL: {'/'.join(FATAL_BUCKETS)}):")
    for k in sorted(set(align) | set(FATAL_BUCKETS) | set(OOF_RATCHET_BUCKETS)):
        n = align.get(k, 0)
        mark = "  FATAL" if k in FATAL_BUCKETS and n else ""
        print(f"  {k:20} {n}{mark}")
    for k in (*FATAL_BUCKETS, *OOF_RATCHET_BUCKETS):
        for rel in samples.get(k, []):
            print(f"  ALIGN {k}: {rel}")
    for rel in samples.get("agree-G5", []):
        print(f"  ALIGN agree-G5 via {_G5_WITNESS.get(rel, '?')}: {rel}")

    # G9 COVERAGE (issue #2108), printed as its own line and NOT as a bucket
    # in the list above. The two ways it can DISAGREE are buckets there —
    # `missed-G9-coverage` for a walk that skipped a scope or a statement the
    # body has, `missed-G9-coverage-observation` for a walk the harness never
    # observed at all — and both are fatal and name their files. Agreement is
    # a second reading of files the chain above has already bucketed, so it
    # carries a count and no membership, and it is outside the "files
    # bucketed" total: a file that both agrees on its verdict and has a fully
    # covered walk is one file, not two.
    covered = set(_GC_COVERED)
    covered_scopes = sum(1 for k in v.gc if k[0] in covered)
    print(f"G9 coverage of the walk (issue #2108; a second axis over the "
          f"files above, not a bucket and outside the total): "
          f"{len(_GC_COVERED)} file(s) over {covered_scopes} scope(s) agree — "
          f"every scope the bodies have is one the model's walk visits, with "
          f"the statement count and the parameter qualifiers it seeds. The "
          f"two `missed-G9-coverage*` buckets above are the disagreements.")

    # G1 DECLARED-ACCESS COVERAGE (issue #2744), its own line for the same
    # reason: the two disagreements are buckets above, the agreement is a
    # count on a second reading and is outside the "files bucketed" total.
    g1_covered = set(_G1_COVERED)
    g1_covered_scopes = sum(1 for k in v.g1cov if k[0] in g1_covered)
    print(f"G1 coverage of the access walk (issue #2744; a second axis over "
          f"the files above, not a bucket and outside the total): "
          f"{len(_G1_COVERED)} file(s) over {g1_covered_scopes} scope(s) "
          f"agree. Every scope the bodies have is one the checker's lowering "
          f"walk visits, with the statement count and the declared parameters "
          f"it seeds. The two `missed-G1-coverage*` buckets above are the "
          f"disagreements.")

    print(f"no-manifest ({len(componentless)} files parsed with no component, "
          f"outside the model's fragment):")
    for code in sorted(nm_codes):
        names = sorted(nm_codes[code])
        print(f"  checker={code:8} {len(names)}")
        if code != "accept":
            # An ACCEPTed componentless file is a backend emit corpus with no
            # composition in it — nothing to say. A REFUSED one is a rejection
            # fixture whose guarantee the model never gets to see, which is
            # the interesting half, so those are named here in full.
            for rel in names:
                print(f"    NO-MANIFEST {code}: {rel}")
    full = FORMAL / "harness" / "out" / "no_manifest.txt"
    # A clean checkout has no out/ yet (the gate creates it when the oracle
    # runs); the no-toolchain tests reach this writer first.
    full.parent.mkdir(parents=True, exist_ok=True)
    full.write_text("".join(
        f"{code}\t{rel}\n" for code in sorted(nm_codes)
        for rel in sorted(nm_codes[code])), encoding="utf-8")
    print(f"  (complete list: {full.relative_to(FORMAL)})")

    return [f"{k}: {rel}" for k in FATAL_BUCKETS for rel in samples.get(k, [])]


# ------------------------------- the out-of-fragment membership ratchet
#
# `out-of-fragment-G5` and `out-of-fragment-G6` say "the model has no fact
# here", and issue #1169's own work could not name an input that makes
# either of them FAIL: by construction they record an ABSENCE, and an
# absence has no wrong answer to catch. That is the same shape as the two
# buckets #1169 promoted to fatal, one level down — a bucket that cannot
# fire is not a gate — and it is the reason eleven files can sit in these
# two and nothing in the tree notices.
#
# What can be judged without judging the contents is MEMBERSHIP. The ledger
# below names the corpus files in each bucket today, and the gate holds the
# tree to it in BOTH directions:
#
#   * a file that JOINS one of these buckets and is not in the ledger fails
#     the gate. A new `undo` shape the `Prog` cannot resolve, or a new
#     G6 purity fixture, can no longer arrive while the model stays silent:
#     somebody has to model it, or write its name down and own the hole.
#   * a ledger entry that is NO LONGER in its bucket fails the gate too and
#     must be DELETED. So the list shrinks only, and a file cannot be parked
#     in it once the model does have a fact about it.
#
# The inputs that make it fail, named: dropping a new
# `examples/rejections/g5_undo_*.rvl` whose `undo` calls a function-typed
# parameter into the corpus reds the gate with `joined out-of-fragment-G5`;
# teaching the exporter to follow a handle's method reference, a dispatched
# arrow and a passed fn (issue #1792) red it with `left out-of-fragment-G5`
# on each of the ten files it newly resolved, until their lines went.
# Deleting the ledger reds it as well while any bucket has a member: a
# missing ratchet reads as a failure, never as nothing to check.
#
# It records NAMES ONLY — no counts, no totals, no line numbers — so the
# file is byte-identical whether it is written under CI's python 3.11 or a
# 3.14 developer venv, which is the shape PR #1214's construct-reach ledger
# settled on for the same reason.
#
# `--write-status` does NOT write it. Regenerating the census is routine and
# a ratchet that widens itself as a side effect of a routine regeneration is
# not a ratchet; widening it takes `--write-ledger` and shows up as its own
# diff hunk.
#
# NOT extended to the generic `out-of-fragment` bucket, deliberately. That
# one collects every checker code the model states no row about at all (A1,
# G7, T1, REVL, HOST-METHOD, ...) and grows with any new type-error fixture
# anywhere in revl, so a ratchet there would red the formal gate on work
# that never touched the formal layer. G5 and G6 are different in kind: the
# model carries a row aimed at each of them — the `U5` registration fold and
# the `C` confinement surface — so "no fact about this file" is a claim
# about a specific row that exists, and that is the claim worth pinning.
# One file per record (issue #1768): `formal/out_of_fragment_ledger/<bucket>/
# <file>.json`, holding `["bucket", "file"]`. It was one JSON object of lists,
# then one record per line; in both, two pull requests that each added a name
# in the same gap, or next to names the other deleted, conflicted. Separate
# files merge. What the ledger is, the path rule, and how to read and
# regenerate it are in `formal/out_of_fragment_ledger.md`, next to it.
#: What the documents call it; the path a test repoints is OOF_LEDGER_PATH.
OOF_LEDGER_NAME = "formal/out_of_fragment_ledger"
OOF_LEDGER_PATH = FORMAL / "out_of_fragment_ledger"
OOF_RATCHET_BUCKETS = ("out-of-fragment-G5", "out-of-fragment-G6",
                       "out-of-fragment-inverse", "out-of-fragment-witnessed")
#: Bytes a record path keeps as is; every other byte is `%XX`.
_LEDGER_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
                         "0123456789_.-")
_LEDGER_CLEAN = _LEDGER_SAFE | {"+"}
_LEDGER_ESCAPED = "_escaped"


def _oof_ledger_path() -> Path:
    """Read the module attribute at call time so a test can repoint it."""
    return OOF_LEDGER_PATH


def _shown(path: Path) -> str:
    """The path a finding names: repo-relative in the tree, and whatever it
    is when a test has pointed the ledger at a scratch directory."""
    try:
        return str(path.relative_to(REPO))
    except ValueError:
        return str(path)


def out_of_fragment_ledger(samples: dict[str, list[str]]) -> dict:
    """The ledger this run's buckets would produce: `{bucket: [file, ...]}`
    for every ratcheted bucket, each list sorted."""
    return {bucket: sorted(set(samples.get(bucket, [])))
            for bucket in OOF_RATCHET_BUCKETS}


def ledger_record_path(bucket: str, rel: str) -> str:
    """Where one record lives, relative to the ledger directory.

    `examples/rejections/x.rvl` under `out-of-fragment-G5` ->
    `out-of-fragment-G5/examples/rejections/x.rvl.json`. A name with a
    character outside `[A-Za-z0-9_.+-]` in a segment, an empty, `.` or `..`
    segment, or a first segment of `_escaped` goes to
    `<bucket>/_escaped/<name>.json` with every byte outside `[A-Za-z0-9_.-]`
    (including `/`) as uppercase `%XX`. Deterministic and injective, the
    same rule as the census cases (`docs/census-artifact/cases/README.md`)."""
    parts = rel.split("/")
    if (all(p and p not in (".", "..") and set(p) <= _LEDGER_CLEAN for p in parts)
            and parts[0] != _LEDGER_ESCAPED):
        return f"{bucket}/{rel}.json"
    escaped = "".join(chr(b) if chr(b) in _LEDGER_SAFE else f"%{b:02X}"
                      for b in rel.encode("utf-8"))
    return f"{bucket}/{_LEDGER_ESCAPED}/{escaped}.json"


def ledger_record_text(bucket: str, rel: str) -> str:
    return json.dumps([bucket, rel]) + "\n"


def ledger_files(doc: dict) -> dict[str, str]:
    """`doc` as the committed directory: `{record path: bytes}`."""
    return {ledger_record_path(bucket, rel): ledger_record_text(bucket, rel)
            for bucket in OOF_RATCHET_BUCKETS for rel in doc.get(bucket, [])}


def _ledger_record_files(root: Path) -> list[str]:
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*")
                  if p.is_file())


def load_out_of_fragment_ledger(path: Path | None = None) -> dict:
    """The committed ledger as `{bucket: [file, ...]}`, every ratcheted bucket
    present and each list sorted. No directory is the empty ledger. Raises
    `ValueError` on a file that is not exactly one record's canonical bytes
    at that record's own path: a malformed record, a bucket the ratchet does
    not hold, a record filed at the wrong path, or any other file."""
    root = _oof_ledger_path() if path is None else Path(path)
    doc: dict = {bucket: [] for bucket in OOF_RATCHET_BUCKETS}
    if not root.exists():
        return doc
    if not root.is_dir():
        raise ValueError(f"{_shown(root)} is not a directory")
    for name in _ledger_record_files(root):
        try:
            text = (root / name).read_text(encoding="utf-8")
            record = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            raise ValueError(f"{name}: not a [bucket, file] record ({e})") from e
        if (not isinstance(record, list) or len(record) != 2
                or not all(isinstance(x, str) for x in record)):
            raise ValueError(f"{name}: not a [bucket, file] record")
        bucket, rel = record
        if bucket not in doc:
            raise ValueError(f"{name}: {bucket!r} is not a ratcheted bucket")
        if ledger_record_path(bucket, rel) != name:
            raise ValueError(f"{name} records {rel} under {bucket}, whose file "
                             f"is {ledger_record_path(bucket, rel)}")
        if text != ledger_record_text(bucket, rel):
            raise ValueError(f"{name}: not the canonical bytes of its record "
                             "(`--write-ledger` writes them)")
        doc[bucket].append(rel)
    return {bucket: sorted(names) for bucket, names in doc.items()}


def write_out_of_fragment_ledger(doc: dict, root: Path) -> None:
    """Make `root` hold exactly `doc`: write each record, delete every other
    file, and remove directories left empty (the directory itself too)."""
    want = ledger_files(doc)
    for name, text in want.items():
        target = root / name
        if not target.is_file() or target.read_text(encoding="utf-8") != text:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
    if not root.is_dir():
        return
    for name in _ledger_record_files(root):
        if name not in want:
            (root / name).unlink()
    for d in sorted((p for p in root.rglob("*") if p.is_dir()),
                    key=lambda p: len(p.parts), reverse=True):
        if not any(d.iterdir()):
            d.rmdir()
    if not any(root.iterdir()):
        root.rmdir()


def show_ledger(path: Path | None = None) -> str:
    """`--show-ledger`: the committed ledger, one `bucket file` per line,
    sorted. Read-only, and it runs nothing: it reads the directory."""
    doc = load_out_of_fragment_ledger(path)
    rows = [f"{bucket} {rel}" for bucket in sorted(doc) for rel in doc[bucket]]
    return "\n".join(rows) if rows else "the out-of-fragment ledger is empty"


def out_of_fragment_ratchet(samples: dict[str, list[str]],
                            write: bool = False) -> list[str]:
    """Hold this run's `out-of-fragment-G5`/`-G6` membership to the committed
    ledger, in both directions. Returns gate-failure strings; `write`
    regenerates the ledger instead and returns nothing.

    Called from `main()` over the WHOLE corpus, never from
    `checker_alignment`: the ratchet is a statement about the corpus, and a
    single-file run of the alignment arms would read every other name in the
    ledger as stale."""
    path = _oof_ledger_path()
    doc = out_of_fragment_ledger(samples)
    if write:
        write_out_of_fragment_ledger(doc, path)
        print(f"{_shown(path)}: out-of-fragment ledger rewritten "
              + " ".join(f"{b}={len(doc[b])}" for b in OOF_RATCHET_BUCKETS))
        return []
    if not path.exists() and any(doc.values()):
        # No directory is the empty ledger, so deleting it claims every
        # bucket is empty; with members in the corpus that is one failure,
        # said as what happened rather than as a joined line for each.
        return [f"{_shown(path)} is missing — the out-of-fragment "
                "buckets have no ratchet, so a file can join them silently; "
                "regenerate with `python3 formal/harness/diff_corpus.py "
                "--write-ledger`"]
    try:
        committed = load_out_of_fragment_ledger(path)
    except ValueError as e:
        return [f"{_shown(path)} is not a readable ledger ({e})"]
    findings: list[str] = []
    for bucket in OOF_RATCHET_BUCKETS:
        have = set(doc[bucket])
        listed = committed.get(bucket)
        if not isinstance(listed, list) or any(
                not isinstance(x, str) for x in listed):
            findings.append(f"{_shown(path)} has no list of names "
                            f"under {bucket!r}")
            continue
        was = set(listed)
        for rel in sorted(have - was):
            findings.append(
                f"joined {bucket}: {rel} — the model has no fact about a "
                "file it did not have to cover before. Give the row that "
                "should see it a case, or record the hole with "
                "`--write-ledger`")
        for rel in sorted(was - have):
            findings.append(
                f"left {bucket}: {rel} — no longer in the bucket, so the "
                "ledger line is stale and must be deleted "
                "(`--write-ledger`)")
    if not findings:
        print("out-of-fragment ratchet: "
              + ", ".join(f"{b} {len(doc[b])}" for b in OOF_RATCHET_BUCKETS)
              + f" — held to {_shown(path)} (shrink-only)")
    return findings


# --------------------------------------------- the census STATUS.md prints
#
# `formal/STATUS.md` used to STATE the census and the alignment buckets in
# prose somebody typed after reading a gate run. It drifted, as prose does:
# at issue #1169 the document claimed "0 formal-strict, 0 formal-found-other"
# while the gate printed 1 and 2, and quoted 654 verdicts over 305 files while
# the gate printed 4526 over 216. Nothing compared the two, so the claim was
# unbacked in both directions at once.
#
# The block between these markers is now RENDERED from the same run that
# prints the buckets, and `main` fails the gate when the checked-in text is
# not what this run produced. Generating is what makes the drift impossible;
# the check is what makes forgetting to regenerate loud.
STATUS_PATH = FORMAL / "STATUS.md"
STATUS_BEGIN = ("<!-- BEGIN GENERATED alignment: regenerate with "
                "`python3 formal/harness/diff_corpus.py --write-status` -->")
STATUS_END = "<!-- END GENERATED alignment -->"


def status_block(census: dict, file_facts: dict, componentless: list[str],
                 refusals: dict, ref: Verdicts, align: dict,
                 mismatches: int = 0) -> str:
    """The generated census + alignment section of `formal/STATUS.md`.

    It names every file in a bucket that fails or ratchets the gate, and it
    carries NO count that moves with the corpus (issue #1768). The census
    totals and the per-bucket file counts are printed by every gate run, and
    they used to be rendered here too, so every pull request that added a
    `.rvl` anywhere in the census directories rewrote the same lines of this
    block and conflicted with every other one, and resolving that took a real
    `lake build`. A count that is a function of the corpus is checked by the
    gate that computes it; storing it here only added a line every pull
    request rewrote. What stays is what a reader cannot get from the run's
    summary at a glance and what only moves when the model's relation to a
    named file moves: the bucket names and their gate class. The FATAL rows
    keep their count because it is zero on every run that passes the gate, so
    it never churns, and a non-zero one is a red gate with its files named
    below. The ratcheted rows carry neither a count nor their members (issue
    #1768): the count moved whenever a pull request added or closed a hole,
    and a sorted member list put two pull requests that each added a name in
    the same gap in conflict. The members are the files of the shrink-only
    `formal/out_of_fragment_ledger/`, one per name, which
    `--show-ledger` prints.

    `census`, `file_facts`, `componentless`, `refusals`, `ref` and
    `mismatches` are still accepted, because the gate's own printout renders
    them; this block deliberately does not."""
    del census, file_facts, componentless, refusals, ref, mismatches

    def para(text: str) -> str:
        # The document is hand-wrapped at 72; a generated block that is not
        # would show up as a wall of diff noise. `break_on_hyphens` off, or
        # `out-of-fragment*` splits mid-token and markdown stops reading the
        # code span.
        return textwrap.fill(" ".join(text.split()), width=72,
                             break_on_hyphens=False, break_long_words=False)

    lines = [
        STATUS_BEGIN,
        "",
        para(
            "The census totals (files, components, statements, verdicts "
            "compared and agreeing) and the file count of every informational "
            "bucket are printed by every gate run, `make formal` and `python3 "
            "formal/harness/diff_corpus.py`, and are not stored here: a count "
            "that moves with the corpus made every pull request that added a "
            "`.rvl` rewrite this block (issue #1768). The block changes only "
            "when a named file joins or leaves a bucket below."),
        "",
        para(
            "Checker alignment over the modeled files. "
            "Every bucket recording a DISAGREEMENT fails the gate, in both "
            "directions: `missed-*` is the model weaker than the checker, "
            "`formal-strict` and `formal-found-other` are the model stricter "
            "than the language that ships. `out-of-fragment*` means the "
            "model has no fact about the rule the checker refused under, not "
            "that it disagrees."),
        "",
        para(
            "An absence cannot disagree, so the two buckets aimed at a row "
            "the model does carry are `ratcheted` instead: "
            f"`{'` and `'.join(OOF_RATCHET_BUCKETS)}` are held to the names "
            f"in `{OOF_LEDGER_NAME}/`, which shrinks only. "
            "A file that JOINS one fails the gate, and a record no longer in "
            "its bucket fails it until it is deleted. So a new `undo` shape "
            "the `Prog` cannot resolve, or a new G6 purity fixture, cannot arrive "
            "while the model stays silent about it. `agree-*` and the "
            "generic `out-of-fragment` stay informational; that one collects "
            "every refusal under a rule the model states no row about, so it "
            "is the list of unbuilt work. `out-of-scope` is informational "
            "too and is not a hole: a type-checker refusal (T1, T2, T3) or "
            "name resolution of declarations and of the lifecycle test DSL, "
            "routed by an explicit rule (`out_of_scope`), so it grows with "
            "corpus work that never touched this layer. The G9 coverage axis "
            "(issue #2108) is not a bucket either: it is a SECOND reading of "
            "a file the chain has already bucketed — whether the checker's "
            "walk of its bodies is complete — so the gate prints its agreeing "
            "count on its own line, and its two disagreements are the FATAL "
            "`missed-G9-coverage` and `missed-G9-coverage-observation` rows "
            "below. Recording the agreement as a bucket would give one file "
            "two of them, which is what the one-bucket-per-file maps the "
            "fatal list, the ratchets and the census total are built on."),
        "",
        "| bucket | files | gate |",
        "| --- | --- | --- |",
    ]
    for k in sorted(set(align) | set(FATAL_BUCKETS) | set(OOF_RATCHET_BUCKETS)):
        if k in FATAL_BUCKETS:
            lines.append(f"| `{k}` | {align.get(k, 0)} | **FATAL** |")
        elif k in OOF_RATCHET_BUCKETS:
            lines.append(f"| `{k}` | in the ledger | ratcheted |")
        else:
            lines.append(f"| `{k}` | printed by the gate | informational |")
    lines.append("")
    # The ratcheted buckets' members are the ledger's files, not a list here
    # (issue #1768): a sorted list put two pull requests that each added a
    # name in the same gap, or next to a name the other closed, in conflict.
    # The gate holds the ledger equal to each bucket in both directions, so
    # pointing at it loses nothing. A FATAL bucket is listed only when it is
    # non-empty, which is a red gate in any case.
    lines.append(para(
        "The members of the ratcheted buckets are not listed here. Each is "
        f"one file under `{OOF_LEDGER_NAME}/<bucket>/`, "
        "which the gate holds equal to its bucket in both directions; "
        "`python3 formal/harness/diff_corpus.py --show-ledger` prints them, "
        "sorted, without running the corpus. A list here put two pull "
        "requests that each added a name next to the other's in conflict "
        "(issue #1768)."))
    lines.append("")
    fatal = [(k, rel) for k in FATAL_BUCKETS
             for rel in sorted(_ALIGN_SAMPLES.get(k, []))]
    if fatal:
        lines.append(para("The files in a FATAL bucket, which is empty on "
                          "every run that passes the gate:"))
        lines.append("")
        lines.extend(f"- `{k}`: `{rel}`" for k, rel in fatal)
        lines.append("")
    if _G5_WITNESS:
        lines.append(para(
            "`agree-G5` says which row saw the crossing: the `U5` "
            "registration count, or the `G` row refusing the component "
            "through the marker rule."))
        lines.append("")
        for rel in sorted(_G5_WITNESS):
            lines.append(f"- `{_G5_WITNESS[rel]}`: `{rel}`")
        lines.append("")
    lines.append(STATUS_END)
    return "\n".join(lines)


def sync_status(block: str, write: bool) -> str | None:
    """Compare the generated block against `formal/STATUS.md`, rewriting it
    when `write`. Returns a gate-failure string on drift, else `None`."""
    text = STATUS_PATH.read_text(encoding="utf-8")
    if STATUS_BEGIN not in text or STATUS_END not in text:
        return (f"formal/STATUS.md has no {STATUS_BEGIN!r} .. {STATUS_END!r} "
                "block to hold the generated census")
    head, rest = text.split(STATUS_BEGIN, 1)
    _old, tail = rest.split(STATUS_END, 1)
    current = STATUS_BEGIN + _old + STATUS_END
    if current == block:
        return None
    if write:
        STATUS_PATH.write_text(head + block + tail, encoding="utf-8")
        print("formal/STATUS.md: generated alignment block rewritten")
        return None
    return ("formal/STATUS.md's generated census is not what this run "
            "produced — rerun `python3 formal/harness/diff_corpus.py "
            "--write-status` and commit the result")


def write_status(ledger: bool = False) -> int:
    """`--write-status`: regenerate the block without the Lean toolchain.
    `--write-ledger`: regenerate the out-of-fragment membership ratchet the
    same way, and NOTHING else.

    The alignment arms read verdicts, and the gate's own differential proves
    the reference and the oracle produce the SAME ones, so the reference side
    alone is enough to render the document. A divergence between them is not
    a STATUS.md question; it fails `main` long before this.

    The two writers are separate on purpose. Rewriting the census is routine
    housekeeping; widening the set of files the model admits it has no fact
    about is not, and must not ride along on it."""
    tsv, file_facts, census = export()
    if not tsv:
        print("nothing extracted — nothing to write")
        return 1
    ref = reference_from_tsv(tsv)
    checker_alignment(file_facts, census["componentless"], ref, tsv,
                      census["refusals"])
    if ledger:
        out_of_fragment_ratchet(_ALIGN_SAMPLES, write=True)
        return 0
    block = status_block(census, file_facts, census["componentless"],
                         census["refusals"], ref, _ALIGN)
    problem = sync_status(block, write=True)
    if problem:
        print(f"  GATE-FAILURE {problem}")
        return 1
    return 0


#: The row kinds that carry an accept/refuse verdict, as (Verdicts field,
#: label). The label names the row and its guarantee for the job summary.
#: `refused` (parse refusals, refusals by definition), `dispositions` and
#: `recoveries` (execution outcomes), `g8surface` and `g5reg` (a surface and a
#: count) and `g1class` (the class the model gave a root, issue #2744) carry no
#: accept/refuse verdict and are not graded (issue #2745).
ROW_KINDS = (
    ("files", "V link (G2, G3)"),
    ("comps", "G marker (G4)"),
    ("providers", "P emission bound (G4)"),
    ("spawns", "W attenuation (cap ceilings)"),
    ("confinements", "C confinement (G6)"),
    ("a9", "A9 provide clause"),
    ("configs", "CD config is data (G4)"),
    ("a2", "A2 acquisition order"),
    ("deferred", "DF deferred position (G4)"),
    ("acquire_pos", "GAQ acquire position (G4)"),
    ("approvals", "AP approval floor (G4)"),
    ("bindings", "BU binding uniqueness (G6)"),
    ("access", "G1 declared access"),
    ("async_sites", "A1 async site"),
    ("async_sigs", "A1S async signature"),
    ("preludes", "PL prelude order"),
    ("intercepts", "IC intercept target"),
    ("methods", "MS method in service"),
    ("places", "MPV model placement"),
    ("model_reach", "MAV model reach"),
    ("councils", "CTV council split"),
    ("g9", "TAINT flow (G9)"),
    ("retain", "RETAIN retention (G9)"),
    ("inv", "INV inverse (G4)"),
    ("sw", "SW witnessed site (G4)"),
    ("a5", "A5 compensation"),
    ("gc", "GC walk coverage (G9)"),
    ("g1cov", "G1C access coverage (G1)"),
    ("g1scope", "G1S access per scope (G1)"),
    ("ev", "EV emission value (G4)"),
    ("ir_disjoint", "IRD provision disjointness over the IR (G2)"),
    ("ir_kept", "IRS IR keeps the composition's slots (G2)"),
    ("cards", "CARD cardinality bound (item 260)"),
)

#: Row kinds whose corpus is one-sided today, as field -> (the side that has no
#: document, why). Shrink-only, like `formal/out_of_fragment_ledger/`: a kind
#: lacking a side that is not named here fails the gate, and an entry naming a
#: side the corpus now has fails it too, so the exemption cannot outlive its
#: reason. The missing side is proved in Lean, not exercised by a document.
ONE_SIDED: dict[str, tuple[str, str]] = {
    "g9": ("accepted", "rows are exported only for a taint refusal the "
           "checker reports, so every document is a refusal"),
    "retain": ("accepted", "rows are exported only for a retention refusal "
               "the checker reports, so every document is a refusal"),
    "inv": ("accepted", "rows are exported only for a G4 inverse refusal the "
            "checker reports, so every document is a refusal"),
    "gc": ("refused", "a document the checker refuses completes no walk, so "
           "it has no row; the refusing side is the Lean "
           "coversB_refuses_* theorems"),
    "g1cov": ("refused", "a document the checker refuses completes no "
              "lowering walk, so it has no row; the refusing side is the "
              "Lean coversAccessB_refuses_* theorems"),
    "ir_disjoint": ("refused", "a row is exported only for a document that "
                    "LOWERED, so every document is one the checker admitted; "
                    "the refusing side is the Lean isolate_entry_is_load_"
                    "bearing mutation witness"),
    "ir_kept": ("refused", "a row is exported only for a document that "
                "lowered, and a kept=ok row is the admitted side by "
                "construction; the failing side is the Lean "
                "isolate_entry_is_load_bearing mutation witness"),
    "cards": ("refused", "a row is exported only for a capability the checker "
              "reports a FINITE bound for, so every document is accepted; the "
              "refusing side is the Lean cardinality_not_vacuous theorem and "
              "the one-crossing mutation in cardinality_coverage"),
}


def _row_refused(field: str, value: object) -> bool:
    """Whether one reference verdict of kind `field` is a refusal. A `files`
    verdict is a (disjoint, closed, link) triple, refused when any is not ok;
    every other graded kind is `ok` or `fail`."""
    if field == "files":
        return any(v != "ok" for v in value)
    return value != "ok"


def row_census(ref: "Verdicts") -> dict[str, dict]:
    """Per graded row kind: its rows, and how many corpus DOCUMENTS are
    accepted and refused. A document is refused for a kind when any of its rows
    of that kind is refused, accepted when it has rows and none is."""
    out: dict[str, dict] = {}
    for field, label in ROW_KINDS:
        refused: set[str] = set()
        accepted: set[str] = set()
        rows = getattr(ref, field)
        for key, value in rows.items():
            doc = key if isinstance(key, str) else key[0]
            (refused if _row_refused(field, value) else accepted).add(doc)
        accepted -= refused
        out[field] = {"label": label, "rows": len(rows),
                      "accepted": len(accepted), "refused": len(refused)}
    return out


def polarity_coverage(census: dict[str, dict]) -> list[str]:
    """The accept-and-refuse rule (issue #2745), as G6's
    `confinement_coverage` states it for its own row: a row kind whose corpus
    has no refused document (or no accepted one) is agreeing vacuously. Every
    graded kind needs both, except the one-sided kinds `ONE_SIDED` names, and a
    stale exemption is a finding too. Returns findings, gate failures."""
    findings: list[str] = []
    for field, c in census.items():
        have = {"accepted": c["accepted"], "refused": c["refused"]}
        exempt = ONE_SIDED.get(field)
        for side, n in have.items():
            if n == 0 and (exempt is None or exempt[0] != side):
                findings.append(
                    f"row polarity {c['label']}: no {side} corpus document, "
                    "so the row can agree vacuously")
        if exempt is not None and have[exempt[0]] != 0:
            findings.append(
                f"row polarity {c['label']}: ONE_SIDED exempts the "
                f"{exempt[0]} side but {have[exempt[0]]} such document(s) "
                "exist now, so delete the exemption")
    return findings


def write_row_census(census: dict[str, dict], path: Path) -> None:
    """Write the census for `formal/scripts/proof_summary.py`, with each
    kind's exemption beside its counts."""
    kinds = {f: dict(c, exempt=({"side": ONE_SIDED[f][0],
                                 "why": ONE_SIDED[f][1]}
                                if f in ONE_SIDED else None))
             for f, c in census.items()}
    path.write_text(json.dumps({"row_kinds": kinds}, indent=1,
                               sort_keys=True) + "\n", encoding="utf-8")


def print_row_census(census: dict[str, dict]) -> None:
    for c in census.values():
        print(f"row polarity: {c['label']}: {c['rows']} rows, "
              f"{c['accepted']} accepted and {c['refused']} refused documents")


#: The bucket every document lands in when BOTH sides admit it: the checker
#: accepts and every model row is `ok`, so neither side refused it.
_REFUSED_BY_NEITHER = "agree-accept"


def agreed_subset(align: dict[str, int], parse_refused: int,
                  componentless: int) -> dict:
    """The agreed subset as numbers (issue #2739).

    `checker_alignment` files every MODELED corpus document in exactly one
    bucket, so the buckets partition those documents. The subset on which the
    model and the shipped checker are claimed to agree is the `agree-*` half:
    the model DECIDES each of those documents and the checker's verdict is the
    same, whether the agreement is an admission (`agree-accept`, where neither
    side refuses) or a refusal (`agree-G4` and the rest). The complement is
    named beside it rather than left to be inferred from the bucket table:

    - each `out-of-fragment*` bucket is a checker refusal under a rule the
      model states no row about, so the model has no fact to agree or
      disagree with;
    - `out-of-scope` is a refusal outside the guarantee backbone by explicit
      rule, not a hole;
    - a `missed-*` / `formal-*` document is a DISAGREEMENT, and every one of
      them fails the gate;
    - the parse refusals and the componentless documents are outside the
      model entirely.

    Returned as counts rather than a string so the printed line and the
    tests read the same partition.
    """
    decided = {k: n for k, n in align.items() if k.startswith("agree-")}
    no_fact = {k: n for k, n in align.items()
               if k.startswith("out-of-fragment")}
    disagree = {k: n for k, n in align.items()
                if k.startswith(("missed-", "formal-"))}
    out_of_scope = {k: n for k, n in align.items() if k == "out-of-scope"}
    return {
        "decided": decided,
        "refused_by_neither": align.get(_REFUSED_BY_NEITHER, 0),
        "no_fact": no_fact,
        "disagree": disagree,
        "out_of_scope": out_of_scope,
        "parse_refused": parse_refused,
        "componentless": componentless,
    }


def format_agreed_subset(a: dict) -> str:
    """One printed line stating the agreed subset (issue #2739)."""
    decided = sum(a["decided"].values())
    refused = decided - a["refused_by_neither"]
    parts = [
        f"agreed subset: {decided} corpus documents the model decides and the "
        f"checker agrees with ({refused} refused by the checker, "
        f"{a['refused_by_neither']} refused by neither side)"
    ]
    if a["no_fact"]:
        parts.append("the model has no fact about " + ", ".join(
            f"{k} {n}" for k, n in sorted(a["no_fact"].items())))
    if a["out_of_scope"]:
        parts.append("outside the guarantee backbone by explicit rule: "
                     + ", ".join(f"{k} {n}" for k, n in sorted(
                         a["out_of_scope"].items())))
    if a["disagree"]:
        parts.append("DISAGREEING (the gate fails): " + ", ".join(
            f"{k} {n}" for k, n in sorted(a["disagree"].items())))
    parts.append(f"outside the model entirely: {a['parse_refused']} parse "
                 f"refusals and {a['componentless']} componentless documents")
    return "; ".join(parts)


def ir_alignment(ref: "Verdicts") -> list[str]:
    """The IR rows against the composition they were lowered from (issue
    #2739). Returns gate failures.

    The `IRS` row is where a lowering defect lands: the document the backends
    consume must carry the same `(key, realm)` provision slots as the source
    composition the model checked, which is the `hk` hypothesis
    `RevL.G2.source_linkOK_ir_disjoint` takes beside `LinkOK`. Where it holds,
    `ir_disjoint_iff_source_disjoint` makes the `IRD` row the model's own
    V-row disjointness for the same file, so the two must agree there; where
    it does not, the file is already a finding and a second one would only
    restate it. A file the checker refuses has no IR row; its refusal is the
    `V`/`X` row's business, not this one's. A file the checker ACCEPTS that
    has none is a finding here, because absence is how a lowering that stops
    emitting a file's components would otherwise pass."""
    findings: list[str] = []
    for rel in _IR_UNLOWERED:
        findings.append(
            f"IR rows missing ({rel}): the checker accepted the file and its "
            "lowered document carries none of the file's components, so the "
            "IRD/IRS rows read nothing")
    for rel, kept in sorted(ref.ir_kept.items()):
        if kept != "ok":
            findings.append(
                f"IR drift ({rel}): the lowered document's provision slots are "
                "not the composition's, so the IR the backends consume is not "
                "the one the model proved")
            continue
        source = ref.files.get(rel)
        disjoint = ref.ir_disjoint.get(rel)
        if source is not None and disjoint != source[0]:
            findings.append(
                f"IR G2 drift ({rel}): the IR says disjoint={disjoint} but the "
                f"model's V row says disjoint={source[0]}")
    return findings


def ir_coverage() -> list[str]:
    """The non-vacuity ratchet for the IR rows (issue #2739).

    A pair of rows that only ever said `ok` over an empty or realm-free
    document would certify nothing about the IR image, so the corpus must
    carry a realm-pinned slot, a composition that provides one key in two
    realms (the case the slot distinction exists for), and a document whose
    spawn templates would collide if the document's own `templates` list did
    not keep them out of the static composition. Also names the components of
    used modules the rows do not cover, so the claim is not wider than the
    rows."""
    findings: list[str] = []
    if not _IR_ROWS:
        return ["ir coverage: no IRD/IRS rows at all. The IR rows are vacuous"]
    components = sum(v["components"] for v in _IR_ROWS.values())
    slots = sum(len(v["slots"]) for v in _IR_ROWS.values())
    realms = sum(v["realms"] for v in _IR_ROWS.values())
    templates = sum(v["templates"] for v in _IR_ROWS.values())
    collisions = sum(1 for v in _IR_ROWS.values() if v["template_collision"])
    spread = 0
    for v in _IR_ROWS.values():
        by_key: dict[str, set] = {}
        for k, r in v["slots"]:
            by_key.setdefault(k, set()).add(r)
        spread += sum(1 for rs in by_key.values() if len(rs) > 1)
    if components == 0:
        findings.append("ir coverage: no IR components. The IR rows are "
                        "vacuous")
    if realms == 0:
        findings.append("ir coverage: NO realm-pinned slot in any lowered "
                        "document. The isolate column is never exercised")
    if spread == 0:
        findings.append("ir coverage: NO composition provides one key in two "
                        "realms, so the slot distinction is never exercised")
    if collisions == 0:
        findings.append("ir coverage: NO document whose spawn templates would "
                        "collide if composed, so the document's own "
                        "`templates` list is never load-bearing")
    if not findings:
        foreign = sum(_IR_FOREIGN.values())
        print(f"ir coverage: {len(_IR_ROWS)} lowered documents, "
              f"{components} components ({templates} spawn templates), "
              f"{slots} static slots, {realms} realm-pinned, "
              f"{spread} keys provided in two realms, "
              f"{collisions} documents kept disjoint only by their templates "
              f"list; {foreign} components of used modules in "
              f"{len(_IR_FOREIGN)} documents are another file's composition "
              "and carry no row")
    return findings


def main() -> int:
    tsv, file_facts, census = export()
    refusals: dict[str, str] = census["refusals"]
    componentless: list[str] = census["componentless"]
    print(
        f"corpus census: {census['files']} .rvl files, "
        f"{census['components']} components, {census['statements']} statements "
        f"= {len(file_facts)} modeled + {len(componentless)} componentless "
        f"+ {len(refusals)} refused at parse"
    )
    # Skips are LISTED, not counted (item 418 step 7). Counting them is how
    # `g4_missing_undo.rvl` — literally the shape G4 forbids — and both G6
    # fixtures sat inside a "(28 parse-error skips, loud)" parenthesis.
    for rel in sorted(refusals):
        print(f"  REFUSED-AT-PARSE {refusals[rel]:8} {rel}")
    if not tsv:
        print("differential oracle: nothing extracted — nothing to diff")
        return 0

    out_dir = FORMAL / "harness" / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    tsv_path = out_dir / "corpus.tsv"
    tsv_path.write_text("\n".join(tsv) + "\n", encoding="utf-8")

    formal_text = run_oracle(tsv_path, out_dir / "formal_verdicts.tsv")
    if formal_text is None:
        return 0
    formal = parse_verdicts(formal_text)
    ref = reference_from_tsv(tsv)
    polarity = row_census(ref)
    write_row_census(polarity, out_dir / "row_census.json")
    print_row_census(polarity)

    mismatches: list[str] = []
    for label, refmap, gotmap in (
            ("file", ref.files, formal.files),
            ("comp", ref.comps, formal.comps),
            ("provider", ref.providers, formal.providers),
            ("spawn", ref.spawns, formal.spawns),
            ("refusal", ref.refused, formal.refused),
            ("teardown", ref.dispositions, formal.dispositions),
            ("recovery", ref.recoveries, formal.recoveries),
            ("confinement", ref.confinements, formal.confinements),
            ("g8_surface", ref.g8surface, formal.g8surface),
            ("g5_registration", ref.g5reg, formal.g5reg),
            ("a9", ref.a9, formal.a9),

            ("config_data", ref.configs, formal.configs),
            ("a2", ref.a2, formal.a2),
            ("deferred", ref.deferred, formal.deferred),
            ("approval", ref.approvals, formal.approvals),
            ("binding", ref.bindings, formal.bindings),
            ("access", ref.access, formal.access),
            ("async_site", ref.async_sites, formal.async_sites),
            ("async_sig", ref.async_sigs, formal.async_sigs),
            ("prelude", ref.preludes, formal.preludes),
            ("intercept", ref.intercepts, formal.intercepts),
            ("method", ref.methods, formal.methods),
            ("model_place", ref.places, formal.places),
            ("model_reach", ref.model_reach, formal.model_reach),
            ("council", ref.councils, formal.councils),
            ("g9", ref.g9, formal.g9),
            ("retain", ref.retain, formal.retain),
            ("g9_coverage", ref.gc, formal.gc),
            ("g1_coverage", ref.g1cov, formal.g1cov),
            ("g1_scope", ref.g1scope, formal.g1scope),
            ("g1_class", ref.g1class, formal.g1class),
            ("inv", ref.inv, formal.inv),
            ("sw", ref.sw, formal.sw),
            ("a5", ref.a5, formal.a5),
            ("emission_value", ref.ev, formal.ev),
            ("ir_disjoint", ref.ir_disjoint, formal.ir_disjoint),
            ("ir_kept", ref.ir_kept, formal.ir_kept),
            ("split", ref.splits, formal.splits),
            ("cardinality", ref.cards, formal.cards)):

        for key, want in refmap.items():
            got = gotmap.get(key)
            if got is None:
                mismatches.append(f"{label} {key}: no formal row")
            elif got != want:
                mismatches.append(f"{label} {key}: reference={want} formal={got}")
    compared = ref.total()
    print(
        f"differential oracle: {compared} verdicts compared "
        f"({len(ref.files)} files + {len(ref.comps)} comps + "
        f"{len(ref.providers)} methods + {len(ref.spawns)} spawns + "
        f"{len(ref.refused)} parse refusals + "
        f"{len(ref.dispositions)} teardowns + "
        f"{len(ref.recoveries)} recoveries + "
        f"{len(ref.confinements)} confinements + "
        f"{len(ref.g8surface)} surfaces + "
        f"{len(ref.g5reg)} teardowns + "
        f"{len(ref.a9)} provide-clause components + "
        f"{len(ref.configs)} config fields + "
        f"{len(ref.a2)} a2 bodies + "
        f"{len(ref.deferred)} deferred-position files + "
        f"{len(ref.ev)} emission-value files + "
        f"{len(ref.approvals)} approval crossings + "
        f"{len(ref.bindings)} binding scopes + "
        f"{len(ref.access)} access components + "
        f"{len(ref.async_sites)} async sites + "
        f"{len(ref.async_sigs)} async signatures + "
        f"{len(ref.preludes)} x 3 declaration-rule components + "
        f"{len(ref.places)} model placements + "
        f"{len(ref.model_reach)} model reach edges + "
        f"{len(ref.councils)} council tie policies + "
        f"{len(ref.g9)} taint walks + "
        f"{len(ref.gc)} coverage scopes + "
        f"{len(ref.g1cov)} access-coverage scopes + "
        f"{len(ref.g1scope)} access scopes + "
        f"{len(ref.g1class)} access root classes + "
        f"{len(ref.retain)} retention refusals + "
        f"{len(ref.inv)} inverse refusals + "
        f"{len(ref.sw)} witnessed-site refusals + "
        f"{len(ref.ir_disjoint)} IR documents (G2)): "
        f"{len(ref.splits)} split-step crash cuts): "
        f"{len(ref.cards)} cardinality bounds): "

        f"{compared - len(mismatches)} agree, {len(mismatches)} mismatch(es)"
    )
    mismatches.extend(teardown_coverage(ref.dispositions))
    mismatches.extend(recovery_coverage(ref.recoveries))
    mismatches.extend(split_coverage(ref.splits))
    mismatches.extend(attenuation_coverage())
    mismatches.extend(confinement_coverage())
    mismatches.extend(prog_coverage())
    mismatches.extend(a9_coverage())

    mismatches.extend(config_coverage())
    mismatches.extend(a2_coverage())
    mismatches.extend(deferred_coverage())
    mismatches.extend(acquire_position_coverage())
    mismatches.extend(emission_value_coverage())
    mismatches.extend(approval_coverage())
    mismatches.extend(binding_coverage())
    mismatches.extend(access_coverage())
    mismatches.extend(async_coverage())
    mismatches.extend(prelude_coverage(ref))
    mismatches.extend(model_coverage())
    mismatches.extend(council_coverage())
    mismatches.extend(g9_coverage())
    mismatches.extend(g9coverage_coverage())
    mismatches.extend(g1coverage_coverage(formal_text))
    mismatches.extend(retain_coverage())
    mismatches.extend(g4inverse_coverage())
    mismatches.extend(sw_coverage())
    mismatches.extend(a5_coverage())
    mismatches.extend(ir_alignment(ref))
    mismatches.extend(ir_coverage())
    mismatches.extend(cardinality_coverage(ref.cards, formal.cards))
    mismatches.extend(polarity_coverage(polarity))

    for m in mismatches[:10]:
        print(f"  MISMATCH {m}")
    if len(mismatches) > 10:
        print(f"  ... and {len(mismatches) - 10} more")

    fatal = checker_alignment(file_facts, componentless, formal, tsv, refusals)
    # The agreed subset, printed rather than left for a reader to reconstruct
    # from the bucket table (issue #2739). It reads `_ALIGN`, which
    # `checker_alignment` has just filled, so it must follow that call.
    print(format_agreed_subset(
        agreed_subset(_ALIGN, len(refusals), len(componentless))))
    # The two buckets that record an absence rather than a disagreement, held
    # to their committed membership so they can fail at all.
    fatal.extend(out_of_fragment_ratchet(_ALIGN_SAMPLES))
    drift = sync_status(
        status_block(census, file_facts, componentless, refusals, ref, _ALIGN,
                     len(mismatches)),
        write=False)
    if drift:
        fatal.append(drift)
    for f in fatal:
        print(f"  GATE-FAILURE {f}")
    return 1 if (mismatches or fatal) else 0


def census_json() -> int:
    """`--census-json`: the oracle census, as one JSON object on stdout.

    This is the source `revl.cert` reads for the component certificate's
    oracle requirement (issue #1768). The census used to be read back out of
    the counts this harness rendered into `formal/STATUS.md`; the block no
    longer stores counts that move with the corpus, so the certificate asks
    the run that computes them. Reference side only, like `--write-status`:
    `verdicts_compared` is every verdict the differential compares, and the
    agreement half is the gate's (`make formal` fails on any mismatch)."""
    import contextlib  # noqa: PLC0415
    import io  # noqa: PLC0415
    import warnings  # noqa: PLC0415

    with warnings.catch_warnings(), contextlib.redirect_stdout(io.StringIO()):
        warnings.simplefilter("ignore")
        tsv, _facts, census = export()
        if not tsv:
            print("nothing extracted: no oracle census", file=sys.stderr)
            return 1
        ref = reference_from_tsv(tsv)
    json.dump({"files": census["files"], "components": census["components"],
               "statements": census["statements"],
               "verdicts_compared": ref.total()}, sys.stdout, sort_keys=True)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    _argv = sys.argv[1:]
    if "--census-json" in _argv:
        sys.exit(census_json())
    if "--show-ledger" in _argv:
        try:
            print(show_ledger())
        except ValueError as e:
            print(f"{_shown(OOF_LEDGER_PATH)} is not a readable ledger ({e})",
                  file=sys.stderr)
            sys.exit(1)
        sys.exit(0)
    if "--write-ledger" in _argv:
        sys.exit(write_status(ledger=True))
    sys.exit(write_status() if "--write-status" in _argv else main())

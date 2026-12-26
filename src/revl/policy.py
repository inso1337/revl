"""Boundary policy — the third leg of the gate (roadmap item 33).

Everything on the G8 surface (`revl audit`) answers *what does this reach?*
Nothing there lets the composition operator state *what may anything here
reach.* This module adds that: a policy file, evaluated against the audit
graph at admission, expressing **absolute authority** over the boundary.

The triad it completes:

    admission (DESIGN §5)   correctness — running consumers stay valid
    audit --diff (item 21)  drift       — a regenerated component didn't widen
    policy (this module)    authority   — nothing reaches what it may not

A policy is a set of allow/deny rules over the *capabilities* a component
reaches — the emission scopes (docs/capabilities.md) and host externs the G8
audit already enumerates per component. Evaluation is pure set operations
over that graph: a component's *reach* is the union of its emission
capabilities and reached externs; a rule constrains that set; a violation
**refuses admission** carrying a why-trace (`revl.why`) that names the
offending chain — which component reaches what it may not, and how.

Three rule families, one file:

  * per **component pattern** — ``component Agent* may reach llm, kv*`` binds
    an allow-list to every component whose name matches the glob; a reach
    outside the union of a component's allow-lists is refused. ``may not
    reach`` is a deny-list that refuses regardless of any allow.
  * per **realm** — ``realm billing may reach db`` binds the same to every
    component isolated into that realm; plus the built-in ``tenants never
    reach each other``, which refuses when two components in *different*
    realms reach a common named boundary (their isolation is not real).
  * the **MCP / agent sandbox** — ``mcp may reach llm, kv*`` is the sandbox
    profile for agent-generated code admitted through the MCP session
    (`revl.mcp.session`): "agent output may reach [llm, kv*] and nothing
    else", enforced as a machine-checked invariant instead of a review
    convention.

The file is a small line DSL (below) or the equivalent JSON; either parses to
the same `Policy`. Patterns are globs (`fnmatch`) over capability tokens; a
reach of ``*`` — an unbounded ``emission`` or a first-class dispatch, a
boundary with no name — never satisfies a closed allow-list unless the
allow-list literally contains ``*``, because an unnameable reach can never be
proven in-bounds.
"""

from __future__ import annotations

import json
import re
import warnings
from collections.abc import Iterable
from dataclasses import dataclass
from fnmatch import fnmatchcase

from . import cap_order
from .errors import RevlError
from .why import CHAIN, SET, TraceStep, WhyTrace


class InertTaintPolicyWarning(UserWarning):
    """A taint policy rule (`<origin>-taint may not reach ...` /
    `... may not declassify <origin>`) was evaluated against an audit that
    carries NO taint surface at all (item 249, Finding 3).

    The taint walk mints an origin only when the program is annotated
    (`Untrusted[T]`) or compiled with derived sources on (`--taint-strict` / the
    untrusted-author profile). Over an unannotated, no-profile program the walk is
    inert, so a taint rule silently matches nothing — an operator must not mistake
    an inert rule for a protecting one. This warns loudly rather than passing clean."""


class InertDenyPolicyWarning(UserWarning):
    """A `may not reach` rule selected a component in this audit, but no reach
    of that component matched any of its patterns — so the rule denies nothing
    (issue #1984, the enforce-time half of the fail-open).

    A deny token that cannot match at all is a `PolicyError` at parse time; a
    WELL-FORMED glob that matches nothing (`mail.sedn` where the boundary is
    `mail.send`) is still a deny-list that protects nothing, and enforcing it
    reads exactly like a clean pass. This warns loudly rather than passing
    clean."""


class InertPairPolicyWarning(UserWarning):
    """A pair rule (`component X may not reach A together with B`) selected a
    component in this audit, but no selected component reaches BOTH
    capabilities, so the rule refuses nothing (issue #2686, the pair form of
    the fail-open issue #1984 closed for deny-lists).

    Each pattern may match a reach somewhere and the pair may still never occur
    in ONE component, which is the only thing a per-component pair rule refuses.
    Enforcing such a rule reads exactly like a clean pass, so this warns loudly
    rather than passing clean."""


class InertOnlyPolicyWarning(UserWarning):
    """An owner-set rule (`only component X may reach C`) appeared in this
    audit, but no NON-owner component reaches C, so the rule refuses nothing
    (issue #3656, the owner-set form of the fail-open issue #1984 closed for
    deny-lists).

    The rule states the owner set instead of the excluded set; when every
    component reaching the capability is an owner, enforcing it reads exactly
    like a clean pass, so this warns loudly rather than passing clean."""

# a reach of `*` is an unbounded emission or a first-class dispatch — a
# boundary the analysis cannot name (docs/capabilities.md). It is the token no
# allow-list can bound implicitly, exactly as G4 treats it.
UNBOUNDED = "*"


# --------------------------------------------------------------------- model

@dataclass(frozen=True)
class Rule:
    """One allow-or-deny rule, bound to a component glob or a realm.

    Exactly one of `component`/`realm` selects the subjects; `allow` is True
    for ``may reach`` (a closed allow-list contribution), False for ``may not
    reach`` (a deny-list contribution). `patterns` are globs over capability
    tokens.
    """
    scope: str                       # "component" | "realm"
    selector: str                    # the glob (component) or realm name
    allow: bool                      # True = allow-list, False = deny-list
    patterns: tuple[str, ...]

    def selects(self, name: str, realms: frozenset[str]) -> bool:
        if self.scope == "component":
            return fnmatchcase(name, self.selector)
        return self.selector in realms


@dataclass(frozen=True)
class PairRule:
    """``component <glob> may not reach <cap> together with <cap>`` (issue
    #2686): the per-component PAIR rule.

    The other reach rules constrain one capability at a time: a deny-list
    refuses `sendEmail`, an allow-list bounds the union of what a component may
    reach, and `tenants never reach each other` pairs components. None of them
    can say "no single component may hold capability X together with capability
    Y". Each capability is legal alone, and the COMBINATION is what an
    operator refuses (a private-data read together with an outbound network
    call). This rule states exactly that: `first` and `second` are capability
    globs, and a component matched by `selector` is refused iff its reach, the
    same `Reach` set the allow/deny legs read, contains a token matching each.

    The two must be DISTINCT reached tokens. One token satisfying both patterns
    is one capability, not the forbidden pair; it is the failure the issue's
    acceptance calls out, where a component "reaching only one of them is
    admitted". Overlapping patterns are therefore harmless rather than an
    accidental deny-list.

    This is the per-component form: what counts is ONE component's reach, so
    two realms (or two components) holding X and Y separately never trip it.
    The whole-composition form is `CompositionPairRule`."""

    selector: str                    # glob over component names
    first: str                       # capability glob
    second: str                      # capability glob

    def selects(self, name: str) -> bool:
        return fnmatchcase(name, self.selector)

    def to_dsl(self) -> str:
        """Render the rule back to the line an operator writes."""
        return (f"component {self.selector} may not reach {self.first} "
                f"together with {self.second}")


@dataclass(frozen=True)
class CompositionPairRule:
    """``composition may not reach <cap> together with <cap>`` (issue #2686,
    second slice): the whole-composition PAIR rule.

    The per-component `PairRule` refuses one component holding both
    capabilities. This rule refuses the COMPOSITION holding both, in different
    components or in one: the union of every component's reach (the whole
    emission set the audit enumerates) must not contain a token matching each
    pattern. Two components holding X and Y separately never trip the
    per-component rule and do trip this one.

    How realms count: they do not. The composition is one boundary, so a
    component isolated into realm `a` that reaches X and a component isolated
    into realm `b` (or in no realm) that reaches Y make the composition hold
    the pair. A realm is a statement about who shares state, not about what the
    operator's composition as a whole can cross, which is exactly the
    composition rule's question. An operator who wants a pair refused only
    inside one component writes the per-component rule, and one who wants
    realms kept apart writes `tenants never reach each other`.

    The two must still be DISTINCT reached tokens, as for `PairRule`; the
    pair may sit in one component, in which case the refusal names that
    component for both."""

    first: str                       # capability glob
    second: str                      # capability glob

    def to_dsl(self) -> str:
        """Render the rule back to the line an operator writes."""
        return (f"composition may not reach {self.first} "
                f"together with {self.second}")


@dataclass(frozen=True)
class OnlyRule:
    """``only component <glob> may reach <cap>[, ...]`` (issue #3656): the
    owner-set reach rule.

    The other reach rules state the EXCLUDED set — `component * may not reach
    net.send` refuses everyone, owner included, and `except` is not part of the
    grammar. This rule states the OWNER set instead: the components matching
    `selector` are the only ones that may reach the `patterns` capabilities.
    A component the selector does NOT match is refused when its reach, the
    same `Reach` set the allow/deny legs read, contains a token matching any
    pattern; the owner itself is not constrained by this rule (a closed
    allow-list still bounds what it may reach, and a deny-list still wins).

    It is not a deny-list over a negated selector and not an allow-list: it
    adds nothing to the owner's own bounds and refuses only non-owners."""

    selector: str                    # glob over component names (the owner set)
    patterns: tuple[str, ...]        # capability globs only the owner may reach

    def selects(self, name: str) -> bool:
        """Whether `name` is an OWNER the rule names."""
        return fnmatchcase(name, self.selector)

    def to_dsl(self) -> str:
        """Render the rule back to the line an operator writes."""
        return (f"only component {self.selector} may reach "
                f"{', '.join(self.patterns)}")


# the units a `ttl` duration may name — parsed to milliseconds, the unit the
# ledger's `expiresAt` clock runs in (docs/design/246-auto-approve.md, invariant
# 3: expiry is checked at the crossing, so the token carries an absolute deadline
# minted from this).
_TTL_UNITS = {"ms": 1, "s": 1000, "m": 60_000, "h": 3_600_000}


def _parse_ttl(text: str) -> int:
    """Parse a `ttl` duration (`10m`, `30s`, `1h`, `500ms`) to milliseconds. A
    bare integer is seconds, matching the human reading of `ttl 30`."""
    raw = text.strip().lower()
    for unit in ("ms", "s", "m", "h"):   # ms before s so `500ms` wins over `s`
        if raw.endswith(unit) and raw[: -len(unit)].strip().isdigit():
            return int(raw[: -len(unit)].strip()) * _TTL_UNITS[unit]
    if raw.isdigit():
        return int(raw) * 1000
    raise ValueError(
        f"malformed ttl {text!r} — expected `<n>[ms|s|m|h]` (a bare number is "
        f"seconds)")


# the units a wasm component's memory ceiling may name (issue #2729). Binary
# units are what a wasm engineer writes; decimal units are accepted too because
# an operator may think in bytes the way a vendor states them.
_MEMORY_UNITS = {
    "": 1, "b": 1,
    "kib": 1024, "mib": 1024 ** 2, "gib": 1024 ** 3,
    "kb": 1000, "mb": 1000 ** 2, "gb": 1000 ** 3,
}


def _parse_memory_bytes(text: str) -> int:
    """Parse a memory ceiling (`1048576`, `8MiB`, `64MB`) to bytes."""
    raw = text.strip().lower().replace("_", "")
    match = re.fullmatch(r"(\d+)\s*([kmg]i?b|b)?", raw)
    if not match:
        raise ValueError(
            f"malformed memory limit {text!r} — expected `<n>[B|KiB|MiB|GiB|"
            f"KB|MB|GB]` (a bare number is bytes)")
    number = int(match.group(1))
    unit = (match.group(2) or "").replace(" ", "")
    if unit == "b":
        unit = ""
    return number * _MEMORY_UNITS[unit]


def _parse_wall_seconds(text: str) -> float:
    """Parse a wall-clock ceiling (`120s`, `5m`, `500ms`) to seconds."""
    return _parse_ttl(text) / 1000.0


@dataclass(frozen=True)
class ApprovalRule:
    """A ``capability C requires approval [ttl D] [require N of {a, b, c}]`` rule
    (item 246, Slice 2; roadmap item 471 adds the quorum clause).

    The operator-owned floor: a capability whose crossing needs a human `yes`,
    minted as a typed `Approval[C]` (the language surface) or a per-call ticket
    (the operator layer). Author code cannot waive it by omission — the rule
    lives in the boundary policy the operator writes, not the source. `pattern`
    is a glob over capability tokens (the same tokens `may reach` constrains);
    `ttl_ms` is the approval's lifetime, defaulted at the crossing when None.

    `require`/`approvers` are the multi-party half (roadmap item 471). A rule
    that names approvers admits only votes attributed to those operators, and
    `require > 1` additionally demands that many DISTINCT approvers cast a vote
    bound to one ticket before any approval is minted. Both default to the
    single-party shape (`require=1`, no named approvers), so every rule written
    before item 471 parses and behaves byte-identically; the fields are appended
    after `ttl_ms` with defaults because the DSL and JSON parse sites construct
    this type positionally."""

    pattern: str
    ttl_ms: int | None = None
    require: int = 1
    approvers: tuple[str, ...] = ()

    def covers(self, token: str) -> bool:
        return fnmatchcase(token, self.pattern)

    def is_quorum(self) -> bool:
        """True when this rule demands MORE THAN ONE distinct approver, which is
        the property that makes a ticket unanswerable by a single `yes`."""
        return self.require > 1

    def names_approvers(self) -> bool:
        """True when this rule restricts who may answer at all. A rule may name
        approvers without demanding several of them (`require 1 of {a, b}` is
        "either human may say yes"); the two clauses are independent."""
        return bool(self.approvers)

    def quorum_text(self) -> str:
        """The clause as the operator wrote it, for refusal messages, so a
        refusal quotes the rule the policy actually carries."""
        return f"require {self.require} of {{{', '.join(self.approvers)}}}"


_QUORUM_CLAUSE = re.compile(r"require\s+(\d+)\s+of\s*\{([^}]*)\}",
                            re.IGNORECASE)


def _parse_approvers(names: Iterable[str]) -> tuple[str, ...]:
    """The approver list of a `require N of {…}` clause (DSL) or `of` key
    (JSON). Refuses an empty list, a duplicate name and a wildcard: a duplicate
    would let one approver supply two of the N votes, and a glob would make the
    set of counted identities depend on a pattern rather than on named
    operators."""
    names = tuple(part.strip() for part in names if part.strip())
    if not names:
        raise ValueError("the `require N of {…}` clause names no approver")
    seen = set()
    for name in names:
        if any(ch.isspace() for ch in name) or "{" in name or "}" in name:
            raise ValueError(
                f"malformed approver {name!r}: approver names are operator "
                f"tokens separated by commas")
        if name == "*":
            raise ValueError(
                "an approver set cannot be `*`: a quorum counts NAMED "
                "operators, and a wildcard would make the count unattributable")
        if name in seen:
            raise ValueError(
                f"duplicate approver {name!r}: a repeated name would let one "
                f"operator supply two votes")
        seen.add(name)
    return names


def _parse_quorum(require_text: str, approvers: tuple[str, ...]) -> int:
    """The N of a `require N of {…}` clause, checked against its list."""
    if not require_text.isdigit() or int(require_text) < 1:
        raise ValueError(
            f"malformed quorum size {require_text!r}: expected `require <N> of "
            f"{{a, b}}` with N a positive integer (0 of anything is not a "
            f"quorum)")
    require = int(require_text)
    if require > len(approvers):
        raise ValueError(
            f"`require {require} of {{{', '.join(approvers)}}}` can never be "
            f"satisfied: only {len(approvers)} approver"
            f"{'' if len(approvers) == 1 else 's'} may vote")
    return require


@dataclass(frozen=True)
class NeverStandingRule:
    """``capability <glob> may never be granted standing`` (issue #1982).

    The clause that was missing between item 246's per-call approval floor and
    the two STANDING forms of the same yes — the item-344 session-scoped grant
    (`revl_approve` with `capability` + `uses`/`ttlMs`) and the item-251
    distilled `AutoApproveRule`. Both record ONE operator yes and then cover
    every later crossing of that capability until `uses` runs out or the TTL
    lapses, and before this clause the bound was exactly the number the operator
    typed at mint time: `capability C requires approval` says the crossing needs
    a yes, but nothing said the yes may not be WIDENED into a standing one.

    A never-standing capability stays USABLE — this is not a deny-list. The
    crossing still prompts, and the single-use exact-hash `revl_approve(hash)`
    still answers it one call at a time, which is the floor Decision 3 of
    docs/design/246-auto-approve.md keeps deliberately available. What the
    clause forbids is the two STANDING shapes, and the direction is fail-closed:
    a grant or distilled rule that names the capability is refused rather than
    minted narrow.

    `pattern` is a glob over capability tokens — the same closed vocabulary a
    `may reach` rule and an `ApprovalRule` are held to (§3.3, issue #1984), so a
    token that could never match is a `PolicyError` at parse time rather than a
    clause that silently refuses nothing."""

    pattern: str

    def covers(self, token: str) -> bool:
        """Whether this rule names `token`.

        A resource-scoped spelling (`gateway.send(host="api.stripe.com")`, the
        item-294 form a ticket renders and a grant stores) is matched on its
        BARE token as well, so `capability gateway.send may never be granted
        standing` is not silently inert against every parametrized spelling of
        the same boundary. A spelling `cap_order` cannot parse matches only as
        itself, the fail-closed direction `_cap_covers` also takes."""
        if fnmatchcase(token, self.pattern):
            return True
        bare = _cap_token(token)
        return bare != token and fnmatchcase(bare, self.pattern)

    def to_dsl(self) -> str:
        return f"capability {self.pattern} may never be granted standing"

    def to_json(self) -> str:
        return self.pattern


def _cap_token(spelling: str) -> str:
    """The bare capability token of a stored spelling, for matching against a
    capability glob. A spelling `cap_order` cannot parse is returned unchanged,
    so it matches only what it is written as.

    The read is the STORED read (issue #1938): the only caller is
    `NeverStandingRule.covers`, a PROHIBITION, so recovering the bare token of a
    spelling that carries a capability's own DECLARED parameter can only make the
    rule match MORE - which is the fail-closed direction for a rule that says
    `may never be granted standing`. The declaration is not in scope here (a
    policy document is loaded on its own), and the bare token is the text before
    `(`, which needs no declaration at all."""
    try:
        return cap_order.parse_stored_cap(spelling).token
    except cap_order.CapError:
        return spelling


@dataclass(frozen=True)
class TaintFlowRule:
    """item 249, Slice D (D2): ``<origin>-taint may not reach <cap>[, ...]
    [without approval]`` — the operator's power over a legitimate-but-dangerous
    taint flow (the exfiltration edge of the lethal trifecta). Read over the
    `taint:<component>:<origin>` audit tokens: a component that carries `origin`
    taint to an emission AND reaches a capability matching `patterns` is refused,
    unless `without_approval` and the reached flow is approval-covered (the
    item-246 surface, declassifier three)."""
    origin: str
    patterns: tuple[str, ...]
    without_approval: bool = False


# --------------------------------------------- item 251: approval distillation
#
# The taint-fold origins an `AutoApproveRule` may `admit` - exactly the set
# the item-249 taint fold enforces (`taint._SOURCE_CLASS_SCOPES`, the set
# `test_taint_fold_visits_every_in_scope_kind` asserts). `secret` is NOT one of
# them: `taint._ORIGIN_CLASSES` lists it, but it is enforced by the separate
# G-SECRET mechanism (item 256) as a REFUSAL at the crossing, never a recorded
# origin, so it can never appear in a `taintOrigins` set and is never
# `admit`-able by any rule (design §2.1, §3.2). Kept here rather than imported
# from `taint` to avoid pulling the type-checker into the policy parser; the
# 414 taint row pins the two to the same set.
#
# `screen` joined in item 521 Slice 2, and it had to: `approval.static_taint`
# INTERSECTS a component's recorded taint with this set, so an origin missing
# here is an origin silently dropped from the taint an auto-approve decision is
# made against. A screen-tainted crossing would have compared as clean and
# auto-approved without an operator ever writing `admitting screen-taint`. The
# widening is therefore fail-CLOSED in every direction it reaches: a screen-
# tainted crossing now prompts unless a rule names it, an unknown admission
# taint now floors to a larger set, and `negative_guarantee` on every existing
# rule now truthfully includes `screen`.
TAINT_FOLD_ORIGINS: frozenset[str] = frozenset(
    {"web", "net", "fs", "model", "input", "screen"})


@dataclass(frozen=True)
class AutoApproveRule:
    """A distilled standing-auto-approve rule (roadmap item 251, Slice 1).

    The typed policy diff item 251 emits: a rule an operator could have written
    by hand, scoped over exactly the tuple an item-33 rule scopes over - a
    component glob, an optional realm, one or more item-294 capability spellings
    (each carrying its resource scope, `gateway.send(host="api.stripe.com")`),
    and the taint origins it `admit`s. Slice 1 is PARSE-ONLY: the rule round-trips
    (`to_dsl`/`to_json` re-parse equal) and is added to `Policy`, but no
    evaluation is wired (that is Slice 2's runtime consume path).

    DSL:

        component <glob> may auto-approve <cap>[, <cap> ...]
            [in realm <name>]
            [admitting <origin>-taint[, <origin>-taint ...]]
            [ttl <D>] [uses <N>]

    `caps` are canonical `cap_order` spellings (parsed and re-rendered through
    `Cap`, so two spellings of one cone compare equal). `admitting` ranges over
    the taint-fold origins only; `admitting secret-taint` is REFUSED at
    parse - `secret` is structurally never admit-able. Every origin not named is
    excluded (the negative guarantee, design §3.2). `ttl_ms`/`uses` bound the
    rule's lifetime exactly as a 344 grant's do."""
    component: str                          # glob over component names
    caps: tuple[str, ...]                   # canonical capability spellings
    realm: str | None = None                # the item-33 `in realm <name>` scope
    admitting: frozenset[str] = frozenset()  # admitted taint-fold origins
    ttl_ms: int | None = None
    uses: int | None = None

    def negative_guarantee(self) -> frozenset[str]:
        """The taint origins this rule can NEVER admit - the complement of
        `admitting` over the taint-fold origins (design §3.2). `secret` is
        not in this set: it is refused by G-SECRET at the crossing, an absolute
        the render sources separately, not one of the symmetric origins."""
        return TAINT_FOLD_ORIGINS - self.admitting

    def to_dsl(self) -> str:
        """Render the rule back to its canonical DSL line (round-trips through
        `parse_policy`). `ttl` is emitted in milliseconds (`<n>ms`), the one
        form `_parse_ttl` reads back without unit ambiguity."""
        out = [f"component {self.component} may auto-approve {', '.join(self.caps)}"]
        if self.realm is not None:
            out.append(f"in realm {self.realm}")
        if self.admitting:
            origins = ", ".join(f"{o}-taint" for o in sorted(self.admitting))
            out.append(f"admitting {origins}")
        if self.ttl_ms is not None:
            out.append(f"ttl {self.ttl_ms}ms")
        if self.uses is not None:
            out.append(f"uses {self.uses}")
        return " ".join(out)

    def to_json(self) -> dict:
        """Render the rule to its JSON entry (round-trips through
        `parse_policy`). Origins are the bare names, not the `-taint` spelling."""
        entry: dict = {"component": self.component, "capabilities": list(self.caps)}
        if self.realm is not None:
            entry["realm"] = self.realm
        if self.admitting:
            entry["admitting"] = sorted(self.admitting)
        if self.ttl_ms is not None:
            entry["ttl"] = f"{self.ttl_ms}ms"
        if self.uses is not None:
            entry["uses"] = self.uses
        return entry


def _canon_cap_spelling(text: str, source, lineno) -> str:
    """Parse one capability spelling through `cap_order` and return its canonical
    string, so a hand-written `gateway.send(host="api.stripe.com")` and the
    distiller's projection of the same cone render byte-identically and compare
    equal. A malformed spelling is a `PolicyError`, not a silent pass-through.

    Deliberately the INPUT-VALIDATION read (`parse_cap`, no declaration in
    scope) and NOT `parse_stored_cap`: this is a spelling a HUMAN wrote into a
    policy document, which is loaded on its own with no composition's
    declarations available. So a policy rule can name a CORE parameter but
    cannot name a capability-declared dimension (issue #1938) — it is refused
    here rather than silently admitted. A rule that must match a declared
    spelling keys on the bare token instead, via `_cap_token` above."""
    try:
        return cap_order.parse_cap(text.strip()).to_str()
    except cap_order.CapError as exc:
        raise PolicyError(source, lineno,
                          f"malformed auto-approve capability {text.strip()!r}: "
                          f"{exc}") from exc


def _parse_admitting(origins: tuple[str, ...], source, lineno) -> frozenset[str]:
    """Parse an `admitting <origin>-taint, ...` list to a validated origin set.

    Each entry is `<origin>-taint`; `<origin>` must be one of the taint-fold
    origins. `admitting secret-taint` is REFUSED: `secret` is enforced by G-SECRET
    at the crossing and is structurally never admit-able (design §2.1, §3.2)."""
    out: set[str] = set()
    for raw in origins:
        token = raw.strip()
        low = token.lower()
        # the DSL spells `<origin>-taint`; JSON carries the bare origin name.
        # Accept both, so the two forms round-trip to the same rule.
        origin = low[:-len("-taint")] if low.endswith("-taint") else low
        if origin == "secret":
            raise PolicyError(
                source, lineno,
                "`admitting secret-taint` is refused - a bound-secret crossing is "
                "refused by G-SECRET (item 256) at the crossing regardless of any "
                "rule, so no auto-approve rule can ever admit `secret`; it is not "
                "one of the admit-able taint-fold origins")
        if origin not in TAINT_FOLD_ORIGINS:
            allowed = ", ".join(f"{o}-taint" for o in sorted(TAINT_FOLD_ORIGINS))
            raise PolicyError(
                source, lineno,
                f"unknown admitting origin {token!r} - an `admitting` clause names "
                f"the taint-fold origins {allowed}")
        out.add(origin)
    return frozenset(out)


def _split_top_level(text: str) -> list[str]:
    """Split a capability list on the top-level commas - the commas NOT inside a
    capability's own `(...)` parameter list or a quoted value. A naive comma
    split would tear `gateway.send(host="a",path="/x")` apart."""
    parts: list[str] = []
    depth = 0
    in_str = False
    current: list[str] = []
    for ch in text:
        if ch == '"':
            in_str = not in_str
            current.append(ch)
        elif ch == "(" and not in_str:
            depth += 1
            current.append(ch)
        elif ch == ")" and not in_str:
            depth -= 1
            current.append(ch)
        elif ch == "," and not in_str and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return [p.strip() for p in parts if p.strip()]


# the clause keywords that terminate the capability list of an `auto-approve`
# line, in the order the grammar writes them. `in realm` is a two-word marker.
_AUTO_APPROVE_CLAUSES = ("in realm", "admitting", "ttl", "uses")


def _parse_auto_approve(head: str, tail: str, source, lineno) -> AutoApproveRule:
    """Parse one ``component <glob> may auto-approve ...`` line (item 251).

    `head` is the text before ` may auto-approve`; `tail` is the caps list and
    its optional `in realm` / `admitting` / `ttl` / `uses` clauses. The clauses
    are located by their keyword markers so the caps list (which may carry
    resource params with their own commas) is not mis-split."""
    parts = head.split()
    if len(parts) != 2 or parts[0].lower() != "component":
        raise PolicyError(
            source, lineno,
            f"an auto-approve rule names one component glob: `component <glob> "
            f"may auto-approve <cap>[, ...] [in realm <r>] [admitting "
            f"<o>-taint,...] [ttl <D>] [uses <N>]`, got {head.strip()!r}")
    component = parts[1]

    # carve the tail into the caps segment and each named clause, scanning the
    # lowercased text for the earliest remaining clause marker.
    segments: dict[str, str] = {}
    rest = tail.strip()
    order: list[str] = ["caps"]
    # find clause positions
    low = rest.lower()
    marks: list[tuple[int, str, str]] = []  # (index, clause-key, literal)
    for clause in _AUTO_APPROVE_CLAUSES:
        idx = 0
        while True:
            found = low.find(clause, idx)
            if found < 0:
                break
            # a marker is a whole word (bounded by start/space on the left, space
            # on the right), so a `ttl`/`uses` substring inside a value is ignored.
            left_ok = found == 0 or low[found - 1].isspace()
            right = found + len(clause)
            right_ok = right >= len(low) or low[right].isspace()
            if left_ok and right_ok:
                marks.append((found, clause, rest[found:found + len(clause)]))
                break
            idx = found + len(clause)
    marks.sort()
    caps_end = marks[0][0] if marks else len(rest)
    caps_text = rest[:caps_end].strip()
    for i, (start, clause, _literal) in enumerate(marks):
        body_start = start + len(clause)
        body_end = marks[i + 1][0] if i + 1 < len(marks) else len(rest)
        segments[clause] = rest[body_start:body_end].strip()
        order.append(clause)

    caps_raw = _split_top_level(caps_text)
    if not caps_raw:
        raise PolicyError(source, lineno,
                          f"an auto-approve rule names at least one capability: "
                          f"{head.strip()!r} may auto-approve <cap>[, ...]")
    caps = tuple(_canon_cap_spelling(c, source, lineno) for c in caps_raw)

    realm: str | None = None
    if "in realm" in segments:
        realm_body = segments["in realm"].split()
        if len(realm_body) != 1:
            raise PolicyError(source, lineno,
                              f"`in realm` names exactly one realm, got "
                              f"{segments['in realm']!r}")
        realm = realm_body[0]

    admitting: frozenset[str] = frozenset()
    if "admitting" in segments:
        admitting = _parse_admitting(
            tuple(_split_top_level(segments["admitting"])), source, lineno)

    ttl_ms: int | None = None
    if "ttl" in segments:
        ttl_body = segments["ttl"].split()
        if len(ttl_body) != 1:
            raise PolicyError(source, lineno,
                              f"`ttl` names exactly one duration, got "
                              f"{segments['ttl']!r}")
        try:
            ttl_ms = _parse_ttl(ttl_body[0])
        except ValueError as exc:
            raise PolicyError(source, lineno, str(exc))

    uses: int | None = None
    if "uses" in segments:
        uses_body = segments["uses"].split()
        if len(uses_body) != 1 or not uses_body[0].isdigit():
            raise PolicyError(source, lineno,
                              f"`uses` names one positive integer, got "
                              f"{segments['uses']!r}")
        uses = int(uses_body[0])

    return AutoApproveRule(component, caps, realm, admitting, ttl_ms, uses)


# ---------------------------------------------- item 290: evidence / register
#
# The closed facet vocabulary, taken VERBATIM from the shipped item-293
# assessment (`registry.assess_evidence`). 290 introduces no new grading: a
# threshold is "at least this recorded status", a hard predicate over an
# objective fact. The status sets are the thresholds an operator may name (the
# strongest few, since a threshold weaker than the bottom status is vacuous);
# `fault-sweep` additionally accepts the numeric `N/N` size floor.
_EVIDENCE_STATUS_THRESHOLDS = {
    "fault-sweep": ("full",),                 # plus the numeric N/N form
    "attestation": ("valid", "present"),
    "inverse-roundtrip": ("pass",),
    "gauntlet": ("admissible", "present"),
    "publisher": ("trusted",),
    "capabilities": ("present",),
    # issue #2804: what the evidence LICENSES. `exact` holds only for an exact
    # verdict; `sampled` holds for a sampled one or a stronger one. No producer
    # of `exact` exists yet, so an `exact` clause fails today, which is the point:
    # a sampled-only candidate grades `review` or `canary` and never `admit`.
    "strength": ("exact", "sampled"),
}

# issue #2753: the operator-declared SOFT outcomes. A soft rule (`<subject>
# <outcome> on evidence [...]`) grades exactly the same closed facet vocabulary
# as a hard rule, but a failing clause NEVER becomes a violation: it maps the
# candidate to the declared graded outcome. `admit` and `quarantine` are
# deliberately absent: they are COMPUTED from the hard predicate (every hard
# clause holds, or one fails), never declared, so an operator cannot weaken the
# gate by labelling a failing clause with an admission.
_SOFT_OUTCOMES = ("observe", "canary", "review")
_COMPUTED_OUTCOMES = ("admit", "quarantine")

# The graded-outcome order: a component's outcome is the STRICTEST failing soft
# outcome, so one review clause is never hidden behind a canary clause. The
# computed outcomes are ordered above the soft ones because a hard failure is
# at least as restrictive as any advisory grade; `refuse` is the gate's own
# final answer, so it is strictest of all.
_OUTCOME_RANK = {
    "admit": 0, "observe": 1, "canary": 2, "review": 3,
    "quarantine": 4, "refuse": 5,
}

# The facets whose evidence is author-produced and therefore UNROOTED unless a
# binding-covering `attestation valid` clause roots them (item 290, §6.2/6.3).
# `attestation` and `publisher` are checked against operator-held inputs (a key,
# a trust set), so they are never self-attested.
_SELF_ATTESTING_FACETS = frozenset({"fault-sweep", "inverse-roundtrip",
                                    "gauntlet", "strength"})

# The declaration-strength floors (item 290, §3.2, adopting 309's order). Item
# 309 records `declared`/`keyed` in the IR (lower.py `_idempotent_register`) and
# item 440 adds `read`, so every floor is recordable: `declared` is the trust-me
# floor, `keyed` is the strong emission register, and `strong` is the floor
# meaning "any register above the trust-me floor" (today `keyed` or `read`).
_REGISTER_LEVELS = ("declared", "keyed", "strong")
_REGISTER_RECORDABLE = frozenset(_REGISTER_LEVELS)

# Floor spellings item 207 RETIRED. `shape-proven` named a register nothing ever
# produced, and over the whole producible vocabulary it was an exact synonym for
# `strong`. Rejected at parse naming the replacement rather than silently
# accepted, which is 290's own precedent for closing a vocabulary in time.
_RETIRED_REGISTER_LEVELS = {"shape-proven": "strong"}


@dataclass(frozen=True)
class EvidenceRule:
    """A ``<subject> requires evidence [<facet> <threshold>, ...]`` rule (item
    290). A hard predicate over the item-293 evidence facets: a conjunction of
    clauses (no scores, no partial credit), fail-closed (a missing facet fails),
    refuse-only (it can append a `Violation`, never widen past a deny or waive
    an approval). `origin` is ``"registry"`` for the origin-scoped
    ``component registry:<glob>`` selector (§3.2), else None.

    Issue #2753 adds the SOFT form ``<subject> <outcome> on evidence [...]``.
    It evaluates the same closed vocabulary, but its failing clauses are
    advisory: `outcome` names the operator's graded disposition (`observe`,
    `canary`, `review`) and the rule never appends a `Violation`. ``outcome is
    None`` is the shipped hard rule; every existing rule keeps that value."""
    scope: str                        # "component" | "realm" | "mcp" | "capability"
    selector: str                     # glob / realm name ("" for mcp)
    origin: str | None                # "registry" for origin-scoped rules, else None
    require: tuple                    # ((facet, threshold), ...) conjunction
    self_attested: bool = False       # explicit unrooted acknowledgment (§6.3)
    outcome: str | None = None        # None = hard; else a `_SOFT_OUTCOMES` member

    def unrooted_facets(self) -> frozenset:
        """The named facets that are UNROOTED — self-attesting evidence not
        covered by a binding `attestation valid` clause in this rule, and not
        operator-run at evaluation time (the mcp-session gauntlet). An unrooted
        facet is a `PolicyError` unless acknowledged (§6.3)."""
        has_valid_attest = any(
            f == "attestation" and t == "valid" for f, t in self.require)
        out = set()
        for facet, _ in self.require:
            if facet not in _SELF_ATTESTING_FACETS:
                continue
            if facet == "gauntlet" and self.scope == "mcp":
                continue  # operator-run session dossier — rooted by construction
            if has_valid_attest:
                continue  # the binding-covering attestation roots it (§6.2)
            out.add(facet)
        return frozenset(out)


@dataclass(frozen=True)
class RegisterRule:
    """A ``capability <glob> requires register <level>`` rule (item 290, §3.2):
    the declaration-strength floor over the item-44/309 honesty ledger. Slice 1
    parses only ``declared`` (the sole register the IR records today); a higher
    floor is a parse error until 309's ledger lands."""
    capability: str                   # glob over capability reach tokens
    at_least: str                     # "declared" | "keyed" | "strong"


@dataclass(frozen=True)
class TeardownRule:
    """A ``requires idempotent-teardown[(strength: <level>)]`` rule (item 309,
    §"question 4" point 3): the operator's unattended-recovery floor. Refuses a
    composition whose recovery surface (any inverse, deferred emission, or
    compensation) contains an entry whose register is below the strength floor,
    under 309's partial order. The bare form is ``strength = "declared"``:
    refuse a fenced/unregistered entry, admit any of the three registers."""
    strength: str                     # "declared" | "keyed" | "strong"


@dataclass(frozen=True)
class ReissueRule:
    """A ``recovery may re-issue owed emissions [(strength: <level>)]`` rule
    (item 440 §(b), item 309 §3b): the operator's knob for the crash-recovery
    RE-ISSUE SEAM.

    Absent — the default — `revl recover` auto-fires NOTHING, which is item 245's
    v1 rule ("recover never auto-fires an owed emission"). Present, it lets
    recovery re-fire an owed deferred emission whose WAL descriptor carries a
    register at or above `strength`, under 309's partial order:

    * bare (``strength = "keyed"``) — only the dedup-safe registers (`keyed`,
      and 440's `read`, which crosses nothing at all). The fire is safe BY
      CONSTRUCTION even if the pre-crash flush actually landed.
    * ``(strength: declared)`` — additionally the author's unverified trust-me
      claim, which an operator may choose to accept.

    An owed emission with NO register is never auto-fired under any strength: the
    ambiguous case stays human-finish, because nothing about it can be proven."""
    strength: str                     # "declared" | "keyed" | "strong"


@dataclass(frozen=True)
class Policy:
    """A parsed boundary policy: rules, the tenants switch, the sandbox."""
    rules: tuple[Rule, ...] = ()
    tenants_isolated: bool = False           # `tenants never reach each other`
    mcp_allow: tuple[str, ...] | None = None  # the agent-sandbox allow-list
    leases_enforced: bool = False            # `leases enforced` (item 61)
    quarantine_required: bool = False        # `quarantine required` (item 45)
    approval_rules: tuple[ApprovalRule, ...] = ()  # `requires approval` (246)
    # item 249, Slice C: `<subject> may not declassify <origin>[, ...]` — the
    # operator's power to forbid a taint downgrade for a component/realm. A
    # deny-list `Rule` (allow=False) whose `patterns` are origin tokens, checked
    # against the `declassify:<origin>` audit surface.
    declassify_rules: tuple[Rule, ...] = ()
    # item 249, Slice D (D2): `<origin>-taint may not reach <cap> [without
    # approval]` — the policy-gated tier over the landed taint tokens.
    taint_flow_rules: tuple[TaintFlowRule, ...] = ()
    source: str | None = None                # file path, for messages
    # item 290: the confidence/evidence admission rules. Defaulting empty so
    # every existing policy file parses byte-identically and evaluates the same.
    evidence_rules: tuple[EvidenceRule, ...] = ()
    register_rules: tuple[RegisterRule, ...] = ()
    # item 309: `requires idempotent-teardown[(strength: <level>)]` — the
    # unattended-recovery floor over the recovery surface. Empty by default so
    # every existing policy parses/evaluates byte-identically.
    teardown_rules: tuple[TeardownRule, ...] = ()
    # item 440: `recovery may re-issue owed emissions [(strength: <level>)]` —
    # the crash-recovery re-issue seam's operator knob. Empty by default so every
    # existing policy parses/evaluates byte-identically AND so a recover with no
    # policy auto-fires nothing.
    reissue_rules: tuple[ReissueRule, ...] = ()
    evidence_root_local: bool = False        # `evidence-root: local` (§6.3)
    # item 251, Slice 1: distilled `component <glob> may auto-approve <caps>`
    # rules. PARSE-ONLY this slice (no evaluation wiring); empty by default so
    # every existing policy parses/evaluates byte-identically.
    auto_approve_rules: tuple[AutoApproveRule, ...] = ()
    # issue #1755: `approvals require bounded crossings` refuses a call whose
    # class-(c) capability has an `unbounded` item-260 ceiling in the crossing
    # component, instead of ticketing it. Off by default.
    approvals_bounded: bool = False
    # issue #1982: `capability <glob> may never be granted standing` — the
    # capabilities an operator's yes may never be WIDENED into a standing grant
    # (item 344) or a distilled auto-approve rule (item 251). Empty by default,
    # so every policy written before this clause parses and behaves
    # byte-identically and nothing is refused that was not refused before.
    never_standing_rules: tuple[NeverStandingRule, ...] = ()
    # issue #2729: generated wasm components are confined by default. A policy
    # may ASK for that confinement (`wasm components confined`) and must then
    # state the ceilings the component runs under (`wasm component limits
    # fuel = ..., memory = ..., wall = ...`); a confinement declaration with no
    # limits is refused at use, never silently defaulted. Absent by default, so
    # every policy written before this clause parses and behaves identically.
    wasm_confined: bool = False
    wasm_fuel: int | None = None
    wasm_memory_bytes: int | None = None
    wasm_wall_seconds: float | None = None
    # issue #2729, slice 2: `wasm tier required` — a generated component may
    # only execute on the wasm tier, whose confinement is physical; a run on a
    # tier with none (py, rust, java, ts, go) is refused, never fallen back to.
    # Off by default, so every earlier policy parses and behaves identically.
    wasm_tier_required: bool = False
    # issue #2686: `component <glob> may not reach <cap> together with <cap>`:
    # the per-component pair rule. Each capability may be legal alone; one
    # component holding both is refused. Empty by default, so every policy
    # written before this rule parses and behaves byte-identically.
    pair_rules: tuple[PairRule, ...] = ()
    # issue #2686, second slice: `composition may not reach <cap> together with
    # <cap>`. The same pair over the union of every component's reach, realm
    # blind. Empty by default, so every earlier policy is byte-identical.
    composition_pair_rules: tuple[CompositionPairRule, ...] = ()
    # issue #3656: `only component <glob> may reach <cap>[, ...]` — the owner-set
    # reach rule: only the components matching the glob may reach the patterns;
    # any other component reaching one is refused. Empty by default, so every
    # policy written before this rule parses and behaves byte-identically.
    only_rules: tuple[OnlyRule, ...] = ()

    def is_empty(self) -> bool:
        return not self.rules and not self.tenants_isolated \
            and self.mcp_allow is None and not self.leases_enforced \
            and not self.quarantine_required and not self.approval_rules \
            and not self.declassify_rules and not self.taint_flow_rules \
            and not self.evidence_rules and not self.register_rules \
            and not self.teardown_rules \
            and not self.reissue_rules \
            and not self.auto_approve_rules \
            and not self.never_standing_rules \
            and not self.pair_rules \
            and not self.composition_pair_rules \
            and not self.only_rules \
            and not self.approvals_bounded \
            and not self.wasm_confined \
            and self.wasm_fuel is None and self.wasm_memory_bytes is None \
            and self.wasm_wall_seconds is None \
            and not self.wasm_tier_required \
            and not self.evidence_root_local

    def reissue_strength(self) -> str | None:
        """The re-issue seam's strength floor for `revl recover`, or None when no
        rule turns the seam on (item 440 §(b)).

        Several rules take the WEAKEST floor, because a policy that says both
        "keyed only" and "declared too" has authorized the wider one; the
        recovery side then admits a descriptor iff it meets that floor. `None`
        means the seam is OFF, which is what every policy written before this
        item — and every recover run with no policy at all — gets."""
        if not self.reissue_rules:
            return None
        from .lower import _REGISTER_RANK  # noqa: PLC0415 — the partial order
        return min((r.strength for r in self.reissue_rules),
                   key=lambda level: _REGISTER_RANK.get(level, 0))

    def requires_approval(self) -> bool:
        """Whether this policy names any approval-required capability — the
        signal that a policy FILE enables the item-246 approval gate (Decision 3:
        `a policy file that names approval-required capabilities`)."""
        return bool(self.approval_rules)

    def approval_rule_for(self, token: str) -> ApprovalRule | None:
        """The first approval rule whose glob covers `token`, or None. The
        crossing reads this to decide whether it needs an `Approval` and, when it
        does, the ttl its token carries."""
        for rule in self.approval_rules:
            if rule.covers(token):
                return rule
        return None

    def never_standing_for(self, token: str) -> NeverStandingRule | None:
        """The first rule that marks `token` never-standing, or None (issue
        #1982). The mint and distillation paths read this to refuse a STANDING
        form of a yes the operator said may never stand; `None` is the ordinary
        case and means the two standing forms keep their item-344/item-251
        behaviour exactly."""
        for rule in self.never_standing_rules:
            if rule.covers(token):
                return rule
        return None


# ------------------------------------------------------------------- parsing

class PolicyError(RevlError):
    """A malformed policy file (a parse error, not a violation)."""


def _split_caps(text: str) -> tuple[str, ...]:
    caps = tuple(part.strip() for part in text.split(",") if part.strip())
    return caps


# The capability vocabulary is CLOSED. A capability token names a boundary in
# the wiring namespace — a dotted identifier path (`mail.send`, `fs.write`;
# docs/capabilities.md §2) — widened by the glob metacharacters a pattern may
# carry. Anything else can never match a capability: whitespace from prose, a
# space-separated list written where a comma belongs, an `except` clause. Those
# are a `PolicyError` AT PARSE TIME, exactly as an unknown evidence facet is
# (§3.3), because a token that cannot match makes the rule carrying it silently
# inert — and for a `may not reach` deny-list that is the fail-open direction
# (issue #1984: the policy is silently a no-op).
_CAP_SEGMENT = re.compile(r"[A-Za-z0-9_*?\[\]!-]+")
_EXCEPT_WORD = re.compile(r"(?:^|\s)except(?:\s|$)", re.IGNORECASE)


def _is_cap_glob(token) -> bool:
    """Whether `token` has the shape of a capability pattern: non-empty
    dot-separated segments over identifier characters and glob metacharacters."""
    if not isinstance(token, str) or not token or token != token.strip():
        return False
    return all(_CAP_SEGMENT.fullmatch(seg) for seg in token.split("."))


def _cap_token_error(token, text: str) -> str:
    """The diagnostic for a token that cannot be a capability pattern.

    An `except` clause gets its own message: it is the prose an operator
    naturally writes, and the reach grammar has nowhere to put a carve-out, so
    the message names the mechanism that does (`requires approval`)."""
    if isinstance(token, str) and _EXCEPT_WORD.search(token):
        names = (f"the rule names {token!r}" if token == text.strip()
                 else f"{text.strip()!r} names {token!r}")
        return (f"`except` is not part of the reach grammar: {names}, "
                f"which is prose, not a capability. A reach "
                f"rule (`component <glob> may [not] reach <cap>[, ...]`) takes "
                f"capability patterns separated by commas and carries no "
                f"carve-out, so an exception cannot be expressed there. Name "
                f"the components the rule applies to instead, or gate the "
                f"crossing with `capability <glob> requires approval [ttl <D>] "
                f"[require <N> of {{a, b}}]` — the item-246 exception "
                f"mechanism, which refuses the reach until it is approved")
    return (f"{token!r} is not a capability glob: {text.strip()!r} names a token "
            f"that can never match a capability. A reach rule takes capability "
            f"patterns separated by commas (`component <glob> may [not] reach "
            f"<cap>[, ...]`, `realm <name> may [not] reach ...`, `mcp may reach "
            f"...`, `<origin>-taint may not reach ...`), and a capability is a "
            f"dotted identifier path such as `mail.send`, optionally globbed "
            f"with `*`, `?` or a character set (docs/capabilities.md §2). It is "
            f"refused at parse time because a rule carrying it would silently "
            f"require or deny nothing (the closed vocabulary of §3.3)")


def _validate_cap_globs(caps: tuple[str, ...], text: str, source,
                        lineno) -> None:
    for token in caps:
        if not _is_cap_glob(token):
            raise PolicyError(source, lineno, _cap_token_error(token, text))


def _pair_token_error(token, text: str) -> str:
    """The diagnostic for a token that cannot be a capability pattern in a pair
    rule (issue #2686).

    The generic reach-rule message would tell the operator to separate the
    tokens with commas, which is exactly wrong for the pair form: the two
    capabilities sit one on each side of `together with`."""
    if isinstance(token, str) and _EXCEPT_WORD.search(token):
        return (f"`except` is not part of the pair grammar: {text.strip()!r} "
                f"names {token!r}, which is prose, not a capability. A pair "
                f"rule (`component <glob> may not reach <cap> together with "
                f"<cap>`) carries no carve-out, so an exception cannot be "
                f"expressed there. Name the components the rule applies to "
                f"instead, or gate the crossing with `capability <glob> "
                f"requires approval` (issue #2686)")
    return (f"{token!r} is not a capability glob: a pair rule is `component "
            f"<glob> may not reach <cap> together with <cap>`, and "
            f"{text.strip()!r} names a token that can never match a "
            f"capability. A capability is a dotted identifier path such as "
            f"`mail.send`, optionally globbed with `*`, `?` or a character set "
            f"(docs/capabilities.md §2), and a pair rule names exactly TWO of "
            f"them, one on each side of `together with`. It is refused at "
            f"parse time because a pair rule carrying it would silently "
            f"refuse nothing (the closed vocabulary of §3.3, issue #2686)")


def _validate_pair_globs(first, second, text: str, source, lineno) -> None:
    for token in (first, second):
        if not _is_cap_glob(token):
            raise PolicyError(source, lineno, _pair_token_error(token, text))


def _json_caps(values, source) -> tuple[str, ...]:
    caps = tuple(values)
    _validate_cap_globs(caps, json.dumps(list(caps)), source, 1)
    return caps


# ------------------------------------------------ item 290: evidence parsing

def _parse_facet_clause(clause: str, source, lineno) -> tuple[str, str]:
    """Parse one ``<facet> <threshold>`` clause into a validated pair.

    The vocabulary is CLOSED: an unknown facet, an unknown status, a numeric
    sweep floor whose numerator differs from its denominator, or any numeric-
    confidence spelling is a `PolicyError` at parse time, so a typo can never
    become a rule that silently requires nothing (§3.3)."""
    parts = clause.split()
    if len(parts) < 2:
        raise PolicyError(source, lineno,
                          f"an evidence clause is `<facet> <threshold>`, got "
                          f"{clause.strip()!r}")
    facet = parts[0]
    threshold = " ".join(parts[1:])
    if facet == "confidence" or _is_float(facet) or _is_float(threshold):
        raise PolicyError(
            source, lineno,
            f"evidence is a hard predicate, not a score: {clause.strip()!r} "
            f"names a numeric confidence. There is no `confidence`, weight, or "
            f"float in the vocabulary (item 290, §2) — threshold an objective "
            f"facet instead, e.g. `fault-sweep full` or `attestation valid`")
    if facet not in _EVIDENCE_STATUS_THRESHOLDS:
        raise PolicyError(
            source, lineno,
            f"unknown evidence facet {facet!r} — the closed vocabulary is "
            f"[{', '.join(sorted(_EVIDENCE_STATUS_THRESHOLDS))}] (item 293's "
            f"assessment facets)")
    if facet == "fault-sweep" and "/" in threshold:
        num, _, den = threshold.partition("/")
        num, den = num.strip(), den.strip()
        if not (num.isdigit() and den.isdigit()):
            raise PolicyError(source, lineno,
                              f"malformed fault-sweep floor {threshold!r} — "
                              f"expected `full` or `<n>/<n>`")
        if int(num) != int(den):
            raise PolicyError(
                source, lineno,
                f"fault-sweep floor {threshold!r} has numerator below "
                f"denominator: the only semantics is all-passed (no partial "
                f"credit, item 290 §2/§3.1), so the numerator must equal the "
                f"denominator — write `{den}/{den}`")
        return ("fault-sweep", f"{int(den)}/{int(den)}")
    allowed = _EVIDENCE_STATUS_THRESHOLDS[facet]
    if threshold not in allowed:
        raise PolicyError(
            source, lineno,
            f"unknown threshold {threshold!r} for facet {facet!r} — expected "
            f"one of [{', '.join(allowed)}]"
            + (" or `<n>/<n>`" if facet == "fault-sweep" else ""))
    return (facet, threshold)


def _is_float(text: str) -> bool:
    try:
        float(text)
        return True
    except (TypeError, ValueError):
        return False


def _parse_require_list(text: str, source, lineno) -> tuple:
    """Parse ``[<facet> <threshold>, ...]`` into a validated conjunction."""
    inner = text.strip()
    if not (inner.startswith("[") and inner.endswith("]")):
        raise PolicyError(source, lineno,
                          f"a `requires evidence` list is `[<facet> <threshold>"
                          f", ...]`, got {text.strip()!r}")
    clauses = [c for c in inner[1:-1].split(",") if c.strip()]
    if not clauses:
        raise PolicyError(source, lineno,
                          "a `requires evidence` rule names no facet")
    return tuple(_parse_facet_clause(c, source, lineno) for c in clauses)


def _split_evidence_body(body: str, source, lineno,
                         rule_name: str) -> tuple[tuple, bool]:
    """Split an evidence rule's ``[...] [self-attested]`` body into its
    validated clause conjunction and the unrooted acknowledgment (§6.3)."""
    self_attested = False
    close = body.rfind("]")
    if close != -1:
        trailer = body[close + 1:].strip().lower()
        if trailer == "self-attested":
            self_attested = True
        elif trailer:
            raise PolicyError(
                source, lineno,
                f"unexpected trailer after `{rule_name} [...]`: "
                f"{body[close + 1:].strip()!r}: only `self-attested` "
                f"is allowed (item 290, §6.3)")
        body = body[:close + 1]
    return _parse_require_list(body, source, lineno), self_attested


def _parse_soft_outcome(outcome: str, source, lineno) -> str:
    """Validate an operator-declared soft outcome (issue #2753).

    `admit` and `quarantine` are COMPUTED from the hard predicate, so naming
    one here is a `PolicyError`: a soft rule may never *declare* an admission
    or a containment, only a review stage. The vocabulary is closed, like every
    other evidence spelling."""
    name = outcome.strip().lower()
    if name in _COMPUTED_OUTCOMES:
        raise PolicyError(
            source, lineno,
            f"`{name}` is a computed graded outcome, not a declarable soft "
            f"outcome: `admit` means every hard clause held and `quarantine` "
            f"follows a hard failure under `quarantine required` (issue "
            f"#2753). A soft rule declares one of "
            f"[{', '.join(_SOFT_OUTCOMES)}]")
    if name not in _SOFT_OUTCOMES:
        raise PolicyError(
            source, lineno,
            f"unknown graded outcome {outcome.strip()!r}: a soft evidence "
            f"rule declares one of [{', '.join(_SOFT_OUTCOMES)}] (issue "
            f"#2753); `admit` and `quarantine` are computed")
    return name


def _parse_evidence_subject(head: str, source, lineno) -> tuple[str, str, str | None]:
    """Parse an evidence-rule subject into ``(scope, selector, origin)``.

    Supports ``component <glob>``, the origin-scoped ``component registry:<glob>``
    (§3.2), ``realm <name>``, ``mcp``, and ``capability <glob>``."""
    parts = head.split()
    if len(parts) == 1 and parts[0].lower() == "mcp":
        return ("mcp", "", None)
    if len(parts) != 2:
        raise PolicyError(
            source, lineno,
            f"unrecognised evidence subject {head!r} — expected `component "
            f"<glob>`, `component registry:<glob>`, `realm <name>`, `mcp`, or "
            f"`capability <glob>`")
    kind, sel = parts[0].lower(), parts[1]
    if kind == "component":
        if sel.startswith("registry:"):
            return ("component", sel[len("registry:"):], "registry")
        if ":" in sel:
            raise PolicyError(
                source, lineno,
                f"unknown origin prefix in {sel!r} — the only origin selector "
                f"is `registry:` (item 290, §3.2); a bare `component <glob>` "
                f"selects by name at any origin")
        return ("component", sel, None)
    if kind == "realm":
        return ("realm", sel, None)
    if kind == "capability":
        return ("capability", sel, None)
    raise PolicyError(
        source, lineno,
        f"unrecognised evidence subject {head!r} — expected `component <glob>`, "
        f"`component registry:<glob>`, `realm <name>`, `mcp`, or `capability "
        f"<glob>`")


def _parse_register_level(level: str, source, lineno) -> str:
    """Validate a `requires register <level>` floor (§3.2). Every level in
    `_REGISTER_LEVELS` is recordable now that 309's ledger and 440's read tier
    have landed. A level item 207 RETIRED is rejected with its replacement named,
    so a policy written against the old vocabulary fails loudly rather than
    grading nothing."""
    lvl = level.strip()
    if lvl in _RETIRED_REGISTER_LEVELS:
        raise PolicyError(
            source, lineno,
            f"register level {lvl!r} was removed (item 207) — write "
            f"{_RETIRED_REGISTER_LEVELS[lvl]!r} instead, which is what it "
            f"graded")
    if lvl not in _REGISTER_LEVELS:
        raise PolicyError(
            source, lineno,
            f"unknown register level {lvl!r} — expected one of "
            f"[{', '.join(_REGISTER_LEVELS)}] (item 290/309)")
    if lvl not in _REGISTER_RECORDABLE:  # pragma: no cover — all levels recordable
        raise PolicyError(
            source, lineno,
            f"register level {lvl!r} is not recordable (item 290, §3.2)")
    return lvl


def _parse_teardown_strength(tail: str, source, lineno) -> str:
    """Parse the `(strength: <level>)` argument of `requires idempotent-teardown`
    (item 309). The bare rule (no argument) is `declared`; an explicit argument
    names a level in `_REGISTER_LEVELS`."""
    inner = tail.strip()
    if not (inner.startswith("(") and inner.endswith(")")):
        raise PolicyError(
            source, lineno,
            f"`requires idempotent-teardown` takes either no argument or "
            f"`(strength: <level>)`, got {tail.strip()!r} (item 309)")
    inner = inner[1:-1].strip()
    key, _, level = inner.partition(":")
    if key.strip().lower() != "strength" or not level.strip():
        raise PolicyError(
            source, lineno,
            f"the `requires idempotent-teardown` argument is "
            f"`(strength: <level>)`, got `({inner})` (item 309)")
    return _parse_register_level(level.strip(), source, lineno)


def _parse_reissue_strength(tail: str, source, lineno) -> str:
    """Parse the `(strength: <level>)` argument of `recovery may re-issue owed
    emissions` (item 440 §(b)). The bare rule is `keyed` — only the dedup-safe
    registers — and an explicit argument names a level in `_REGISTER_LEVELS`."""
    inner = tail.strip()
    if not (inner.startswith("(") and inner.endswith(")")):
        raise PolicyError(
            source, lineno,
            f"`recovery may re-issue owed emissions` takes either no argument or "
            f"`(strength: <level>)`, got {tail.strip()!r} (item 440)")
    inner = inner[1:-1].strip()
    key, _, level = inner.partition(":")
    if key.strip().lower() != "strength" or not level.strip():
        raise PolicyError(
            source, lineno,
            f"the `recovery may re-issue owed emissions` argument is "
            f"`(strength: <level>)`, got `({inner})` (item 440)")
    return _parse_register_level(level.strip(), source, lineno)


def _validate_evidence_rooting(rules, root_local: bool) -> None:
    """After the whole policy is parsed, refuse any evidence rule that
    thresholds an UNROOTED self-attesting facet without an acknowledgment — per
    rule (`self-attested`) or policy-wide (`evidence-root: local`) — per §6.3.
    Deferred to here because `evidence-root: local` may appear on any line."""
    if root_local:
        return
    for rule in rules:
        if rule.self_attested:
            continue
        unrooted = rule.unrooted_facets()
        if unrooted:
            raise PolicyError(
                rule.selector or "<policy>", None,
                f"evidence rule thresholds self-attested facet(s) "
                f"[{', '.join(sorted(unrooted))}] with no root: an author-"
                f"produced dossier is only as good as its trust root (item 290, "
                f"§6). Root it with a binding-covering `attestation valid` "
                f"clause, or acknowledge it explicitly — add `self-attested` to "
                f"the rule, or `evidence-root: local` to the policy")


def _parse_wasm_limits(rest: str, source: str | None,
                       lineno: int) -> dict[str, int | float]:
    """Parse the limit set of `wasm component limits ...` (issue #2729).

    All three ceilings are written together: fuel, memory and wall. A partial
    set is refused at parse time rather than filled in later, because a policy
    that says "confined" and means "unbounded on one axis" reads like a
    promise it does not keep."""
    body = rest.strip()
    if body.startswith(":"):
        body = body[1:].strip()
    pieces = [piece.strip() for piece in body.split(",") if piece.strip()]
    if not pieces:
        raise PolicyError(
            source, lineno,
            "`wasm component limits` names no limits — expected "
            "`fuel = <n>, memory = <n>, wall = <n>`")
    values: dict[str, int | float] = {}
    for piece in pieces:
        key, sep, raw = piece.partition("=")
        if not sep:
            bits = piece.split(None, 1)
            if len(bits) != 2:
                raise PolicyError(
                    source, lineno,
                    f"malformed wasm limit {piece!r} — expected "
                    f"`<fuel|memory|wall> = <value>`")
            key, raw = bits
        key = key.strip().lower()
        raw = raw.strip()
        if key not in ("fuel", "memory", "wall"):
            raise PolicyError(
                source, lineno,
                f"unknown wasm component limit {key!r} — the ceilings are "
                f"`fuel`, `memory` and `wall`")
        if key in values:
            raise PolicyError(source, lineno,
                              f"wasm component limit `{key}` named twice")
        try:
            if key == "fuel":
                values[key] = int(raw.replace("_", ""))
            elif key == "memory":
                values[key] = _parse_memory_bytes(raw)
            else:
                values[key] = _parse_wall_seconds(raw)
        except ValueError as exc:
            raise PolicyError(source, lineno, str(exc))
    missing = [key for key in ("fuel", "memory", "wall") if key not in values]
    if missing:
        raise PolicyError(
            source, lineno,
            f"`wasm component limits` must state fuel, memory and wall "
            f"together; missing {', '.join(missing)}")
    _validate_wasm_limit_values(values, source, lineno)
    return values


def _validate_wasm_limit_values(values, source: str | None,
                                lineno: int) -> None:
    """Reject a limit set that cannot confine anything.

    A non-positive fuel or wall ceiling would trap (or unboundedly wait) before
    any candidate could run, and a memory ceiling below one wasm page cannot be
    instantiated at all, so either is a parse error rather than a mysterious
    `trapped` verdict later."""
    if values["fuel"] <= 0:
        raise PolicyError(source, lineno,
                          "wasm component `fuel` must be a positive number")
    if values["wall"] <= 0:
        raise PolicyError(source, lineno,
                          "wasm component `wall` must be a positive duration")
    if values["memory"] < 65536:
        raise PolicyError(
            source, lineno,
            "wasm component `memory` must be at least one 64 KiB wasm page")


def _parse_dsl(text: str, source: str | None) -> Policy:
    """The line DSL. Grammar (blank lines and ``#`` comments ignored):

        component <glob>  may reach      <cap>[, <cap> ...]
        component <glob>  may not reach  <cap>[, <cap> ...]
        only component <glob> may reach  <cap>[, <cap> ...]   (issue #3656)
        realm <name>      may reach      <cap>[, <cap> ...]
        realm <name>      may not reach  <cap>[, <cap> ...]
        mcp               may reach      <cap>[, <cap> ...]
        agent             may reach      <cap>[, <cap> ...]   (alias of mcp)
        tenants never reach each other
        wasm components confined
        wasm component limits fuel = <n>, memory = <n>, wall = <n>
    """
    rules: list[Rule] = []
    tenants = False
    mcp_allow: tuple[str, ...] | None = None
    leases_enforced = False
    quarantine_required = False
    approvals_bounded = False
    wasm_confined = False
    wasm_fuel: int | None = None
    wasm_memory_bytes: int | None = None
    wasm_wall_seconds: float | None = None
    wasm_tier_required = False
    approval_rules: list[ApprovalRule] = []
    declassify_rules: list[Rule] = []
    taint_flow_rules: list[TaintFlowRule] = []
    evidence_rules: list[EvidenceRule] = []
    register_rules: list[RegisterRule] = []
    teardown_rules: list[TeardownRule] = []
    reissue_rules: list[ReissueRule] = []
    auto_approve_rules: list[AutoApproveRule] = []
    never_standing_rules: list[NeverStandingRule] = []
    pair_rules: list[PairRule] = []
    composition_pair_rules: list[CompositionPairRule] = []
    only_rules: list[OnlyRule] = []
    evidence_root_local = False
    for lineno, raw in enumerate(text.splitlines(), start=1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        low = line.lower()
        if low == "tenants never reach each other":
            tenants = True
            continue
        # item 290, §6.3: the policy-wide unrooted acknowledgment.
        if low in ("evidence-root: local", "evidence-root local"):
            evidence_root_local = True
            continue
        # issue #2753: the ADVISORY graded form,
        # `<subject> <outcome> on evidence [...]`. It evaluates the same closed
        # clause vocabulary as `requires evidence`, but a failing clause never
        # appends a violation; the rule names the operator's graded disposition
        # instead. Checked before the hard form so a typo'd outcome gets a
        # diagnostic naming the allowed vocabulary rather than falling through
        # to the reach grammar.
        phrase = " on evidence"
        at = low.find(phrase)
        if at != -1:
            # Split the ORIGINAL line at the lowercased phrase's offset, so a
            # mixed-case `ON EVIDENCE` is still read as the soft form.
            head = line[:at]
            tail = line[at + len(phrase):]
            parts = head.split()
            if len(parts) < 2:
                raise PolicyError(
                    source, lineno,
                    f"a soft evidence rule is `<subject> <outcome> on evidence "
                    f"[<facet> <threshold>, ...]`, got {raw.strip()!r}; the "
                    f"outcome is one of [{', '.join(_SOFT_OUTCOMES)}] (issue "
                    f"#2753)")
            outcome = _parse_soft_outcome(parts[-1], source, lineno)
            scope, selector, origin = _parse_evidence_subject(
                " ".join(parts[:-1]), source, lineno)
            require, self_attested = _split_evidence_body(
                tail.strip(), source, lineno, f"{outcome} on evidence")
            evidence_rules.append(
                EvidenceRule(scope, selector, origin, require, self_attested,
                             outcome))
            continue
        # item 290: `<subject> requires evidence [<facet> <threshold>, ...]
        # [self-attested]`. Checked before the approval/reach loops (it shares
        # neither phrase). A trailing `self-attested` is the per-rule unrooted
        # acknowledgment (§6.3).
        if "requires evidence" in low:
            head, _, tail = line.partition(" requires evidence")
            scope, selector, origin = _parse_evidence_subject(
                head.strip(), source, lineno)
            require, self_attested = _split_evidence_body(
                tail.strip(), source, lineno, "requires evidence")
            evidence_rules.append(
                EvidenceRule(scope, selector, origin, require, self_attested))
            continue
        # item 290, §3.2: `capability <glob> requires register <level>`.
        if "requires register" in low:
            head, _, tail = line.partition(" requires register")
            parts = head.split()
            if len(parts) != 2 or parts[0].lower() != "capability":
                raise PolicyError(
                    source, lineno,
                    f"a `requires register` rule names one capability glob: "
                    f"`capability <glob> requires register <level>`, got "
                    f"{raw.strip()!r}")
            level = _parse_register_level(tail.strip(), source, lineno)
            register_rules.append(RegisterRule(parts[1], level))
            continue
        # item 309 §"question 4", point 3: `requires idempotent-teardown` and its
        # `requires idempotent-teardown(strength: <level>)` form — the operator's
        # unattended-recovery floor. Document-global: it refuses a composition
        # whose recovery surface (an inverse, a deferred emission, a compensation)
        # contains an entry below the named strength floor. The bare form means
        # `strength: declared` (refuse a fenced/unregistered entry).
        if "requires idempotent-teardown" in low:
            _, _, tail = line.partition("requires idempotent-teardown")
            tail = tail.strip()
            strength = "declared"
            if tail:
                strength = _parse_teardown_strength(tail, source, lineno)
            teardown_rules.append(TeardownRule(strength))
            continue
        # item 440 §(b): `recovery may re-issue owed emissions` and its
        # `(strength: <level>)` form — the crash-recovery re-issue seam's
        # operator knob. Document-global, like the teardown floor: it authorizes
        # `revl recover` to auto-fire an OWED deferred emission whose WAL
        # descriptor carries a register at or above the floor. Absent, recover
        # auto-fires nothing (item 245's v1 rule), so the DEFAULT is closed.
        if "recovery may re-issue owed emissions" in low:
            _, _, tail = line.partition("recovery may re-issue owed emissions")
            tail = tail.strip()
            strength = "keyed"
            if tail:
                strength = _parse_reissue_strength(tail, source, lineno)
            reissue_rules.append(ReissueRule(strength))
            continue
        # item 249, Slice D (D2): `<origin>-taint may not reach <cap>[, ...]
        # [without approval]`. Checked before the generic `may not reach` loop
        # (it CONTAINS that phrase) so the taint tier is not misread as a reach
        # rule. The subject is the taint origin, not a component/realm.
        if "-taint may not reach" in low:
            origin = line[:low.find("-taint may not reach")].strip()
            tail = line[low.find("-taint may not reach") + len("-taint may not reach"):]
            without_approval = False
            low_tail = tail.lower()
            if low_tail.rstrip().endswith("without approval"):
                without_approval = True
                tail = tail[:low_tail.rstrip().rfind("without approval")]
            caps = _split_caps(tail)
            if not origin or not caps:
                raise PolicyError(source, lineno,
                                  f"a taint-flow rule is `<origin>-taint may not "
                                  f"reach <cap>[, ...] [without approval]`, got "
                                  f"{raw.strip()!r}")
            _validate_cap_globs(caps, tail, source, lineno)
            taint_flow_rules.append(
                TaintFlowRule(origin, caps, without_approval))
            continue
        # item 249, Slice C: `<subject> may not declassify <origin>[, ...]` — the
        # operator forbids a taint downgrade. `<subject>` is `component <glob>`
        # or `realm <name>`, exactly as the reach rules. Checked before the
        # reach-verb loop so `declassify` is not mistaken for a capability token.
        if "may not declassify" in low:
            idx = low.find("may not declassify")
            head = line[:idx].strip()
            origins = _split_caps(line[idx + len("may not declassify"):])
            if not origins:
                raise PolicyError(source, lineno,
                                  f"policy line names no taint origin: "
                                  f"{raw.strip()!r}")
            parts = head.split()
            if len(parts) == 2 and parts[0].lower() == "component":
                declassify_rules.append(Rule("component", parts[1], False, origins))
            elif len(parts) == 2 and parts[0].lower() == "realm":
                declassify_rules.append(Rule("realm", parts[1], False, origins))
            else:
                raise PolicyError(source, lineno,
                                  f"unrecognised declassify subject {head!r} — "
                                  f"expected `component <glob>` or `realm <name>`")
            continue
        # the approval gate (item 246, Slice 2): `capability <glob> requires
        # approval [ttl <D>] [require <N> of {a, b, c}]`. Operator-owned: an
        # author cannot waive it by omission, so the requirement lives here, not
        # in the source (Decision 3). The optional quorum clause is roadmap item
        # 471; when absent the rule keeps the single-approver shape.
        if "requires approval" in low:
            head, _, tail = line.partition(" requires approval")
            parts = head.split()
            if len(parts) != 2 or parts[0].lower() != "capability":
                raise PolicyError(source, lineno,
                                  f"a `requires approval` rule names one "
                                  f"capability glob: `capability <glob> requires "
                                  f"approval [ttl <D>] [require <N> of {{a, b}}]`, "
                                  f"got {raw.strip()!r}")
            ttl_ms = None
            require, approvers = 1, ()
            rest = tail.strip()
            match = _QUORUM_CLAUSE.search(rest)
            if match:
                try:
                    approvers = _parse_approvers(match.group(2).split(","))
                    require = _parse_quorum(match.group(1), approvers)
                except ValueError as exc:
                    raise PolicyError(source, lineno, str(exc))
                rest = (rest[: match.start()] + " " + rest[match.end():]).strip()
            if rest:
                ttl_parts = rest.split()
                if len(ttl_parts) != 2 or ttl_parts[0].lower() != "ttl":
                    raise PolicyError(source, lineno,
                                      f"unexpected trailer after `requires "
                                      f"approval`: {rest!r}, only `ttl <D>` and "
                                      f"`require <N> of {{a, b}}` are allowed")
                try:
                    ttl_ms = _parse_ttl(ttl_parts[1])
                except ValueError as exc:
                    raise PolicyError(source, lineno, str(exc))
            approval_rules.append(
                ApprovalRule(parts[1], ttl_ms, require, approvers))
            continue
        # the quarantine tier (item 45): require an untrusted candidate to prove
        # itself in the wasm sandbox before it may be admitted to a hosted tier
        # (docs/quarantine-tier.md). Enforced at swap; an operator with
        # `quarantine-bypass` authority (item 55) may override.
        if low in ("quarantine required", "quarantine is required"):
            quarantine_required = True
            continue
        # component leases (item 61): promote the advisory workspace warning to
        # an admission refusal — a swap that replaces a component another
        # operator leases is refused (docs/component-leases.md).
        if low in ("leases enforced", "leases are enforced"):
            leases_enforced = True
            continue
        # issue #1755: refuse a call whose approval would cover an `unbounded`
        # number of crossings (item 260) rather than ask a human to bound it
        if low in ("approvals require bounded crossings",
                   "approvals require a bounded crossing count"):
            approvals_bounded = True
            continue
        # issue #2729: the wasm confinement switch and the ceilings a generated
        # component runs under. The two clauses are independent on purpose: a
        # policy may require confinement without (yet) naming limits, and that
        # combination is REFUSED at use (`wasm_confinement.limits_from_policy`)
        # rather than quietly running unbounded.
        if low in ("wasm components confined", "wasm component confined"):
            wasm_confined = True
            continue
        # issue #2729, slice 2: refuse a tier with no physical confinement
        if low in ("wasm tier required", "wasm tier is required"):
            wasm_tier_required = True
            continue
        wasm_limits_seen = False
        for prefix in ("wasm component limits", "wasm components limits",
                       "wasm limits"):
            if low.startswith(prefix):
                values = _parse_wasm_limits(line[len(prefix):], source, lineno)
                wasm_fuel = int(values["fuel"])
                wasm_memory_bytes = int(values["memory"])
                wasm_wall_seconds = float(values["wall"])
                # naming the ceilings IS asking for confinement; the JSON form
                # treats a limits object the same way, so the two spellings of
                # one policy cannot disagree.
                wasm_confined = True
                wasm_limits_seen = True
                break
        if wasm_limits_seen:
            continue
        if low.startswith("wasm "):
            raise PolicyError(
                source, lineno,
                f"unrecognised wasm policy line: {raw.strip()!r} — expected "
                f"`wasm components confined` or `wasm component limits "
                f"fuel = <n>, memory = <n>, wall = <n>`")
        # item 251, Slice 1: `component <glob> may auto-approve <caps> [in realm
        # <r>] [admitting <o>-taint,...] [ttl <D>] [uses <N>]`. Checked before the
        # `may reach` loop (it shares neither verb, but this keeps the distilled
        # tier visibly separate). Parse-only this slice - no evaluation wiring.
        if "may auto-approve" in low:
            head, _, tail = line.partition(" may auto-approve")
            auto_approve_rules.append(
                _parse_auto_approve(head.strip(), tail, source, lineno))
            continue
        # issue #1982: `capability <glob> may never be granted standing`. Checked
        # before the generic reach loop (it shares no verb, but this keeps the
        # standing-authority clauses together). It is NOT a reach rule and NOT a
        # deny-list: the capability stays usable and still prompts per crossing -
        # what it forbids is the two STANDING forms of one yes (the item-344
        # grant and the item-251 distilled auto-approve rule).
        if "may never be granted standing" in low:
            idx = low.find("may never be granted standing")
            head = line[:idx].strip()
            parts = head.split()
            if len(parts) != 2 or parts[0].lower() != "capability":
                raise PolicyError(
                    source, lineno,
                    f"a never-standing rule names one capability glob: "
                    f"`capability <glob> may never be granted standing`, got "
                    f"{raw.strip()!r}")
            _validate_cap_globs((parts[1],), parts[1], source, lineno)
            never_standing_rules.append(NeverStandingRule(parts[1]))
            continue
        # issue #2686: `component <glob> may not reach <cap> together with
        # <cap>` (per component) and `composition may not reach <cap> together
        # with <cap>` (the whole composition): the PAIR rules. Checked before
        # the generic reach loop (they CONTAIN `may not reach`) so the two
        # capabilities are read as a pair rather than as one whitespace-bearing
        # token.
        # issue #3656: `only component <glob> may reach <cap>[, ...]` — the
        # owner-set reach rule: only the components matching the glob may
        # reach the capabilities; any other component reaching one is refused.
        # Checked before the pair and generic reach loops (the line CONTAINS
        # `may reach`, and its head is `only component <glob>`, which the
        # generic loop would refuse as an unrecognised subject).
        if low.startswith("only "):
            only_form = "only component <glob> may reach <cap>[, ...]"
            if " may not reach " in low:
                raise PolicyError(
                    source, lineno,
                    f"the owner-set rule is an allow form: {only_form}, not "
                    f"`may not reach`; got {raw.strip()!r}")
            idx = low.find(" may reach ")
            if idx == -1:
                raise PolicyError(source, lineno,
                                  f"an `only` rule is {only_form}, got "
                                  f"{raw.strip()!r}")
            head = line[:idx].strip()
            raw_caps = line[idx + len(" may reach "):]
            caps = _split_caps(raw_caps)
            if not caps:
                raise PolicyError(source, lineno,
                                  f"an `only` rule names the capabilities only "
                                  f"the owner may reach: {only_form}, got "
                                  f"{raw.strip()!r}")
            try:
                _validate_cap_globs(caps, raw_caps, source, lineno)
            except PolicyError as exc:
                raise PolicyError(
                    source, lineno,
                    f"{exc.message} An owner-set rule is {only_form}.") \
                    from exc
            parts = head.split()
            if len(parts) != 3 or parts[0].lower() != "only" \
                    or parts[1].lower() != "component":
                raise PolicyError(
                    source, lineno,
                    f"the owner-set rule selects components: {only_form}, got "
                    f"{raw.strip()!r}")
            only_rules.append(OnlyRule(parts[2], caps))
            continue
        pair_forms = ("`component <glob> may not reach <cap> together with "
                      "<cap>` or `composition may not reach <cap> together "
                      "with <cap>`")
        if " together with " in low:
            marker = " may not reach "
            if marker not in low:
                raise PolicyError(
                    source, lineno,
                    f"a pair rule is {pair_forms}. It refuses holding BOTH "
                    f"capabilities, so it has no allow form; got "
                    f"{raw.strip()!r}")
            idx = low.find(marker)
            head = line[:idx].strip()
            tail = line[idx + len(marker):]
            together = low.find(" together with ", idx + len(marker))
            if together == -1:
                raise PolicyError(
                    source, lineno,
                    f"a pair rule puts one capability on each side of "
                    f"`together with`: {pair_forms}, got {raw.strip()!r}")
            first = line[idx + len(marker):together].strip()
            second = line[together + len(" together with "):].strip()
            parts = head.split()
            is_composition = len(parts) == 1 and parts[0].lower() == "composition"
            if not is_composition and (len(parts) != 2
                                       or parts[0].lower() != "component"):
                raise PolicyError(
                    source, lineno,
                    f"a pair rule selects components or the composition: "
                    f"{pair_forms}. A realm-scoped pair rule is not "
                    f"supported (a realm does not change what the "
                    f"composition holds; see docs/boundary-policy.md), got "
                    f"{raw.strip()!r}")
            if not first or not second:
                raise PolicyError(
                    source, lineno,
                    f"a pair rule names two capabilities, one on each side of "
                    f"`together with`: {pair_forms}, got {raw.strip()!r}")
            _validate_pair_globs(first, second, tail, source, lineno)
            if is_composition:
                composition_pair_rules.append(
                    CompositionPairRule(first, second))
            else:
                pair_rules.append(PairRule(parts[1], first, second))
            continue
        if low.rstrip().endswith(" together with"):
            # the marker with no second capability is still a pair rule being
            # written, not a whitespace-bearing capability token.
            raise PolicyError(
                source, lineno,
                f"a pair rule names two capabilities, one on each side of "
                f"`together with`: {pair_forms}, got {raw.strip()!r}")
        # <head> may [not] reach <caps>
        for verb, allow in (("may not reach", False), ("may reach", True)):
            idx = low.find(verb)
            if idx == -1:
                continue
            head = line[:idx].strip()
            raw_caps = line[idx + len(verb):]
            caps = _split_caps(raw_caps)
            if not caps:
                raise PolicyError(source, lineno,
                                  f"policy line names no capability: {raw.strip()!r}")
            _validate_cap_globs(caps, raw_caps, source, lineno)
            parts = head.split()
            if len(parts) == 2 and parts[0].lower() == "component":
                rules.append(Rule("component", parts[1], allow, caps))
            elif len(parts) == 2 and parts[0].lower() == "realm":
                rules.append(Rule("realm", parts[1], allow, caps))
            elif len(parts) == 1 and parts[0].lower() in ("mcp", "agent"):
                if not allow:
                    raise PolicyError(source, lineno,
                                      "the mcp/agent sandbox is an allow-list; "
                                      "write `mcp may reach ...`, not `may not`")
                mcp_allow = caps if mcp_allow is None else mcp_allow + caps
            else:
                raise PolicyError(source, lineno,
                                  f"unrecognised policy subject {head!r} — expected "
                                  f"`component <glob>`, `realm <name>`, or `mcp`")
            break
        else:
            raise PolicyError(source, lineno,
                              f"unrecognised policy line: {raw.strip()!r}")
    _validate_evidence_rooting(evidence_rules, evidence_root_local)
    return Policy(tuple(rules), tenants, mcp_allow, leases_enforced,
                  quarantine_required, tuple(approval_rules),
                  tuple(declassify_rules), tuple(taint_flow_rules), source,
                  tuple(evidence_rules), tuple(register_rules),
                  tuple(teardown_rules),
                  tuple(reissue_rules),
                  evidence_root_local,
                  tuple(auto_approve_rules),
                  approvals_bounded=approvals_bounded,
                  never_standing_rules=tuple(never_standing_rules),
                  wasm_confined=wasm_confined,
                  wasm_fuel=wasm_fuel,
                  wasm_memory_bytes=wasm_memory_bytes,
                  wasm_wall_seconds=wasm_wall_seconds,
                  wasm_tier_required=wasm_tier_required,
                  pair_rules=tuple(pair_rules),
                  composition_pair_rules=tuple(composition_pair_rules),
                  only_rules=tuple(only_rules))


def _parse_json(text: str, source: str | None) -> Policy:
    """The JSON equivalent of the DSL — same `Policy`, machine-authored.

    { "components": [{"pattern": "Agent*", "allow": [...], "deny": [...]}],
      "realms":     [{"realm": "billing", "allow": [...], "deny": [...]}],
      "tenants":    {"neverReachEachOther": true},
      "pairs":      [{"component": "Agent*",
                      "together": ["fs.read", "network.call"]}],
      "compositionPairs": [{"together": ["fs.read", "network.call"]}],
      "mcp":        {"allow": [...]} }
    """
    try:
        doc = json.loads(text)
    except json.JSONDecodeError as exc:
        raise PolicyError(source, exc.lineno, f"invalid policy JSON: {exc.msg}")
    if not isinstance(doc, dict):
        raise PolicyError(source, 1, "a JSON policy must be an object")
    rules: list[Rule] = []
    for entry in doc.get("components") or []:
        pat = entry.get("pattern") or entry.get("component") or "*"
        if entry.get("allow") is not None:
            rules.append(Rule("component", pat, True,
                              _json_caps(entry["allow"], source)))
        if entry.get("deny"):
            rules.append(Rule("component", pat, False,
                              _json_caps(entry["deny"], source)))
    for entry in doc.get("realms") or []:
        realm = entry.get("realm")
        if realm is None:
            raise PolicyError(source, 1, "a realm rule needs a `realm` name")
        if entry.get("allow") is not None:
            rules.append(Rule("realm", realm, True,
                              _json_caps(entry["allow"], source)))
        if entry.get("deny"):
            rules.append(Rule("realm", realm, False,
                              _json_caps(entry["deny"], source)))
    tenants = bool((doc.get("tenants") or {}).get("neverReachEachOther"))
    mcp = doc.get("mcp") or {}
    mcp_allow = (_json_caps(mcp["allow"], source)
                 if mcp.get("allow") is not None else None)
    leases_enforced = bool((doc.get("leases") or {}).get("enforced"))
    quarantine_required = bool((doc.get("quarantine") or {}).get("required"))
    approvals_bounded = bool(
        (doc.get("approvalCeilings") or {}).get("refuseUnbounded"))
    approval_rules: list[ApprovalRule] = []
    for entry in doc.get("approvals") or []:
        cap = entry.get("capability") or entry.get("pattern")
        if not cap:
            raise PolicyError(source, 1,
                              "an approval rule needs a `capability` glob")
        ttl_ms = None
        if entry.get("ttl") is not None:
            try:
                ttl_ms = _parse_ttl(str(entry["ttl"]))
            except ValueError as exc:
                raise PolicyError(source, 1, str(exc))
        require, approvers = 1, ()
        raw_of = entry.get("of")
        raw_require = entry.get("require")
        if raw_of is not None or raw_require is not None:
            # roadmap item 471. The two keys are written together or not at all:
            # defaulting a missing `require` to the length of `of` would turn a
            # typo into a unanimous quorum, so an incomplete clause is refused.
            if raw_of is None or raw_require is None:
                raise PolicyError(source, 1,
                                  "an approval quorum needs both `require` and "
                                  "`of`: {\"require\": 2, \"of\": [\"a\", "
                                  "\"b\"]}")
            if not isinstance(raw_of, list) or not all(
                    isinstance(name, str) for name in raw_of):
                raise PolicyError(source, 1,
                                  "the `of` approver list must be a list of "
                                  "operator names")
            try:
                approvers = _parse_approvers(raw_of)
                require = _parse_quorum(str(raw_require), approvers)
            except ValueError as exc:
                raise PolicyError(source, 1, str(exc))
        approval_rules.append(ApprovalRule(cap, ttl_ms, require, approvers))
    declassify_rules: list[Rule] = []
    for entry in doc.get("declassify") or []:
        sel = entry.get("component") or entry.get("realm")
        scope = "realm" if entry.get("realm") else "component"
        origins = entry.get("deny") or entry.get("origins")
        if not sel or not origins:
            raise PolicyError(source, 1,
                              "a declassify rule needs a `component`/`realm` "
                              "selector and a `deny`/`origins` list")
        declassify_rules.append(Rule(scope, sel, False, tuple(origins)))
    taint_flow_rules: list[TaintFlowRule] = []
    for entry in doc.get("taintFlow") or doc.get("taint_flow") or []:
        origin = entry.get("origin")
        caps = entry.get("reach") or entry.get("deny")
        if not origin or not caps:
            raise PolicyError(source, 1,
                              "a taint-flow rule needs an `origin` and a "
                              "`reach`/`deny` capability list")
        taint_flow_rules.append(
            TaintFlowRule(origin, _json_caps(caps, source),
                          bool(entry.get("withoutApproval")
                               or entry.get("without_approval"))))
    evidence_root_local = str(doc.get("evidenceRoot") or "").lower() == "local"
    evidence_rules: list[EvidenceRule] = []
    for entry in doc.get("evidence") or []:
        self_attested = bool(entry.get("selfAttested")
                             or entry.get("self_attested"))
        raw_outcome = entry.get("outcome")
        outcome = (_parse_soft_outcome(str(raw_outcome), source, 1)
                   if raw_outcome is not None else None)
        require_obj = entry.get("require") or {}
        if not isinstance(require_obj, dict) or not require_obj:
            raise PolicyError(source, 1,
                              "an evidence rule needs a non-empty `require` map "
                              "of {facet: threshold}")
        require = tuple(
            _parse_facet_clause(f"{facet} {threshold}", source, 1)
            for facet, threshold in require_obj.items())
        if entry.get("mcp"):
            evidence_rules.append(
                EvidenceRule("mcp", "", None, require, self_attested, outcome))
            continue
        if entry.get("capability"):
            evidence_rules.append(
                EvidenceRule("capability", entry["capability"], None, require,
                             self_attested, outcome))
            continue
        if entry.get("realm"):
            evidence_rules.append(
                EvidenceRule("realm", entry["realm"], None, require,
                             self_attested, outcome))
            continue
        comp = entry.get("component")
        if not comp:
            raise PolicyError(source, 1,
                              "an evidence rule needs a `component`, `realm`, "
                              "`capability`, or `mcp` selector")
        scope, selector, origin = _parse_evidence_subject(
            f"component {comp}", source, 1)
        evidence_rules.append(
            EvidenceRule(scope, selector, origin, require, self_attested,
                         outcome))
    register_rules: list[RegisterRule] = []
    for entry in doc.get("registers") or []:
        cap = entry.get("capability") or entry.get("pattern")
        if not cap:
            raise PolicyError(source, 1,
                              "a register rule needs a `capability` glob")
        level = _parse_register_level(
            str(entry.get("atLeast") or entry.get("at_least") or ""), source, 1)
        register_rules.append(RegisterRule(cap, level))
    teardown_rules: list[TeardownRule] = []
    reissue_rules: list[ReissueRule] = []
    for entry in doc.get("idempotentTeardown") or []:
        strength = _parse_register_level(
            str(entry.get("strength") or "declared"), source, 1)
        teardown_rules.append(TeardownRule(strength))
    # item 251, Slice 1: the `autoApprovals` array, the JSON equivalent of the
    # `may auto-approve` DSL line. Parse-only, additive.
    auto_approve_rules: list[AutoApproveRule] = []
    for entry in doc.get("autoApprovals") or []:
        component = entry.get("component")
        caps_raw = entry.get("capabilities") or entry.get("caps")
        if not component or not caps_raw:
            raise PolicyError(source, 1,
                              "an auto-approve rule needs a `component` glob and a "
                              "non-empty `capabilities` list")
        caps = tuple(_canon_cap_spelling(str(c), source, 1) for c in caps_raw)
        realm = entry.get("realm")
        admitting = _parse_admitting(
            tuple(str(o) for o in (entry.get("admitting") or [])), source, 1)
        ttl_ms = None
        if entry.get("ttl") is not None:
            try:
                ttl_ms = _parse_ttl(str(entry["ttl"]))
            except ValueError as exc:
                raise PolicyError(source, 1, str(exc))
        uses = entry.get("uses")
        if uses is not None:
            uses = int(uses)
        auto_approve_rules.append(
            AutoApproveRule(component, caps, realm, admitting, ttl_ms, uses))
    # issue #1982: the `neverStanding` array, the JSON equivalent of the
    # `capability <glob> may never be granted standing` line. Each entry is a
    # capability glob, either bare or as `{"capability": "..."}`.
    never_standing_rules: list[NeverStandingRule] = []
    for entry in doc.get("neverStanding") or []:
        if isinstance(entry, str):
            cap = entry
        elif isinstance(entry, dict):
            cap = entry.get("capability") or entry.get("pattern")
        else:
            cap = None
        if not cap:
            raise PolicyError(source, 1,
                              "a never-standing entry needs a `capability` glob")
        _validate_cap_globs((cap,), cap, source, 1)
        never_standing_rules.append(NeverStandingRule(cap))
    # issue #2686: the `pairs` array, the JSON equivalent of
    # `component <glob> may not reach <cap> together with <cap>`. Each entry is
    # {"component": "<glob>", "together": ["<cap>", "<cap>"]}.
    pair_rules: list[PairRule] = []
    for entry in doc.get("pairs") or []:
        component = entry.get("component") if isinstance(entry, dict) else None
        together = entry.get("together") if isinstance(entry, dict) else None
        if not component or not isinstance(together, list) \
                or len(together) != 2:
            raise PolicyError(
                source, 1,
                "a pair rule needs a `component` glob and a `together` list "
                "of exactly two capability patterns: {\"component\": "
                "\"Agent*\", \"together\": [\"fs.read\", \"network.call\"]}")
        first, second = (str(token) for token in together)
        _validate_pair_globs(first, second, json.dumps(together), source, 1)
        pair_rules.append(PairRule(str(component), first, second))
    # issue #2686, second slice: the `compositionPairs` array, the JSON
    # equivalent of `composition may not reach <cap> together with <cap>`. Each
    # entry is {"together": ["<cap>", "<cap>"]}; it takes no selector.
    composition_pair_rules: list[CompositionPairRule] = []
    for entry in doc.get("compositionPairs") or []:
        together = entry.get("together") if isinstance(entry, dict) else None
        if not isinstance(together, list) or len(together) != 2:
            raise PolicyError(
                source, 1,
                "a composition pair rule needs a `together` list of exactly "
                "two capability patterns: {\"together\": [\"fs.read\", "
                "\"network.call\"]}")
        first, second = (str(token) for token in together)
        _validate_pair_globs(first, second, json.dumps(together), source, 1)
        composition_pair_rules.append(CompositionPairRule(first, second))
    # issue #3656: the `only` array, the JSON equivalent of
    # `only component <glob> may reach <cap>[, ...]`. Each entry is
    # {"component": "<glob>", "reach": ["<cap>", ...]}.
    only_rules: list[OnlyRule] = []
    for entry in doc.get("only") or []:
        component = entry.get("component") if isinstance(entry, dict) else None
        reach = entry.get("reach") if isinstance(entry, dict) else None
        if not component or not isinstance(reach, list) or not reach:
            raise PolicyError(
                source, 1,
                "an owner-set rule needs a `component` glob and a non-empty "
                "`reach` list of capability patterns: {\"component\": "
                "\"Owner\", \"reach\": [\"net.send\"]}")
        caps = _json_caps(reach, source)
        only_rules.append(OnlyRule(str(component), caps))
    # issue #2729: the `wasm` object, the JSON equivalent of the two DSL
    # clauses. `limits` implies confinement; `confined` without `limits` is
    # parsed (so the policy reads as written) but refused at use.
    wasm = doc.get("wasm") or {}
    if not isinstance(wasm, dict):
        raise PolicyError(source, 1,
                          "`wasm` must be an object with `confined` and/or "
                          "`limits`")
    unknown = sorted(set(wasm) - {"confined", "limits", "tierRequired"})
    if unknown:
        raise PolicyError(
            source, 1,
            f"`wasm` names {', '.join(unknown)}, which this policy does not "
            f"read; it reads `confined`, `limits` and `tierRequired`")
    wasm_confined = bool(wasm.get("confined"))
    wasm_tier_required = bool(wasm.get("tierRequired"))
    wasm_fuel = wasm_memory_bytes = wasm_wall_seconds = None
    raw_limits = wasm.get("limits")
    if raw_limits is not None:
        if not isinstance(raw_limits, dict):
            raise PolicyError(source, 1,
                              "`wasm.limits` must be an object with `fuel`, "
                              "`memory` and `wall`")
        unknown = sorted(set(raw_limits) - {"fuel", "memory", "wall"})
        if unknown:
            raise PolicyError(
                source, 1,
                f"`wasm.limits` names {', '.join(unknown)}; the ceilings are "
                f"`fuel`, `memory` and `wall`")
        missing = [key for key in ("fuel", "memory", "wall")
                   if raw_limits.get(key) is None]
        if missing:
            raise PolicyError(
                source, 1,
                f"`wasm.limits` must state fuel, memory and wall together; "
                f"missing {', '.join(missing)}")
        try:
            wasm_fuel = int(str(raw_limits["fuel"]).replace("_", ""))
            memory = raw_limits["memory"]
            wasm_memory_bytes = (
                int(memory) if isinstance(memory, int) and not isinstance(memory, bool)
                else _parse_memory_bytes(str(memory)))
            wall = raw_limits["wall"]
            wasm_wall_seconds = (
                float(wall) if isinstance(wall, (int, float))
                and not isinstance(wall, bool)
                else _parse_wall_seconds(str(wall)))
        except (TypeError, ValueError) as exc:
            raise PolicyError(source, 1, f"`wasm.limits`: {exc}")
        _validate_wasm_limit_values(
            {"fuel": wasm_fuel, "memory": wasm_memory_bytes,
             "wall": wasm_wall_seconds}, source, 1)
        wasm_confined = True
    _validate_evidence_rooting(evidence_rules, evidence_root_local)
    return Policy(tuple(rules), tenants, mcp_allow, leases_enforced,
                  quarantine_required, tuple(approval_rules),
                  tuple(declassify_rules), tuple(taint_flow_rules), source,
                  tuple(evidence_rules), tuple(register_rules),
                  tuple(teardown_rules),
                  tuple(reissue_rules),
                  evidence_root_local,
                  tuple(auto_approve_rules),
                  approvals_bounded=approvals_bounded,
                  never_standing_rules=tuple(never_standing_rules),
                  wasm_confined=wasm_confined,
                  wasm_fuel=wasm_fuel,
                  wasm_memory_bytes=wasm_memory_bytes,
                  wasm_wall_seconds=wasm_wall_seconds,
                  wasm_tier_required=wasm_tier_required,
                  pair_rules=tuple(pair_rules),
                  composition_pair_rules=tuple(composition_pair_rules),
                  only_rules=tuple(only_rules))


def parse_policy(text: str, source: str | None = None) -> Policy:
    """Parse policy text — JSON when it opens with ``{``, else the line DSL."""
    return (_parse_json(text, source) if text.lstrip().startswith("{")
            else _parse_dsl(text, source))


def load_policy(path: str) -> Policy:
    """Read and parse a policy file."""
    with open(path, encoding="utf-8") as handle:
        return parse_policy(handle.read(), source=path)


# ---------------------------------------------------------- the audit graph

@dataclass(frozen=True)
class Reach:
    """One boundary a component reaches, with its provenance for the trace."""
    token: str                 # the capability token or extern name (or `*`)
    via: str                   # the emission label / extern it came through
    kind: str                  # "emission" | "host"


def component_reach(audit: dict, name: str) -> list[Reach]:
    """The set of boundaries a component reaches, off the G8 audit graph.

    Two sources, both already enumerated by `revl audit`:
      * emission capabilities — the scope each emission call site may cross;
      * reached host externs — host code the component's body reaches.
    A `*` on either side is the unnameable boundary, carried through verbatim.

    A reached extern contributes its DECLARED capability scope when it has one
    (`extern emission[db] fn pg_write` contributes `db`) and its own NAME when
    it does not (`extern emission fn send` contributes `send`) — the
    `capabilities or (name,)` rule the rest of the system already keys scoped
    crossings by: `lower._extern_emission_caps`, `emission_analysis`'s
    witnessed seed, `audit_diff._capability_registers`, and item 343's approval
    `ClassMap`. Before item 247 this surface used the name unconditionally, so a
    directly-emitted `emission[db]` extern put `pg_write` in reach while
    `capability_registers` and the approval fold both said `db` — and a rule
    written `capability db requires register keyed` selected nothing, giving an
    operator less floor than they asked for with no diagnostic. The audit's
    `externs` enumeration is unchanged and still keyed by NAME: it is the
    host-code table (class, backends, ref provenance), not the token namespace.
    """
    stats = (audit.get("boundary") or {}).get(name) or {}
    out: list[Reach] = []
    seen: set[tuple[str, str]] = set()

    def add(token: str, via: str, kind: str) -> None:
        key = (token, kind)
        if key not in seen:
            seen.add(key)
            out.append(Reach(token, via, kind))

    for label, caps in (stats.get("capabilities") or {}).items():
        for cap in caps:
            add(cap, label, "emission")
    for ext in stats.get("externs") or []:
        for token in ext.get("capabilities") or (ext.get("name"),):
            add(token, ext.get("name"), "host")
    return out


def _entry_realms(entry: dict) -> frozenset[str]:
    """Every realm one component entry is placed in: its `isolate` map values
    and its `routes` realm sets.

    An `isolate` value is a single-realm placement of a provide or require
    key; a `routes` entry is the item-162 multi-realm placement
    (`realms(...)`) of a require key, which lowering keeps in its own field.
    This is the one definition of those placement fields: `component_realms`
    and the admission realm-removal walk (`admit_profile._realm_sets`) both
    read it, so the policy selection and the removal check cannot drift
    (issue #3121)."""
    realms = set((entry.get("isolate") or {}).values())
    for route in (entry.get("routes") or {}).values():
        realms.update(route.get("realms") or ())
    return frozenset(realms)


def component_realms(manifest: dict, name: str) -> frozenset[str]:
    """The realms a component is placed in (its `isolate` map values and its
    `routes` realm sets, see `_entry_realms`).

    The policy selects a component by every realm it is placed in, so a routed
    requirer is selected by every realm it routes across, exactly as a pinned
    requirer is selected by the one realm it pins (issue #3121).

    A component with no placement lives in the shared realm and is *not* a
    tenant — the tenants rule only pairs components that each name a realm.
    """
    for entry in manifest.get("components") or []:
        if entry.get("name") == name:
            return _entry_realms(entry)
    return frozenset()


# ----------------------------------------------------------- the evaluation

@dataclass(frozen=True)
class Violation:
    """One way the composition breaches the policy."""
    kind: str                        # capability | deny | pair | tenant
                                     #   | mcp-sandbox | approval | declassify
                                     #   | taint-flow | evidence | register
    component: str
    token: str                       # for a pair rule, both tokens joined by
                                     #   ` + `; every other kind reaches one
    message: str
    why: WhyTrace
    # item 274: the navigable-refusal map for this violation, computed from the
    # same tables that refused (navigate.py). Optional and additive — a
    # violation with no navigate threads nothing onto its `RevlError`, so every
    # existing surface is byte-identical. Already redacted for the
    # untrusted-author view at construction.
    navigate: dict | None = None

    def render(self) -> str:
        from .why import render as render_why  # noqa: PLC0415
        return self.message + "\n" + render_why(self.why)


def _matches_any(token: str, patterns: tuple[str, ...]) -> bool:
    return any(fnmatchcase(token, pat) for pat in patterns)


def _allowed(token: str, allow: tuple[str, ...]) -> bool:
    """Is `token` inside a closed allow-list? `*` (unbounded) is only ever
    allowed by a literal `*` in the list — an unnameable reach can never be
    proven in-bounds by a named pattern."""
    if token == UNBOUNDED:
        return UNBOUNDED in allow
    return _matches_any(token, allow)


def _deny_matches(token: str, patterns: tuple[str, ...]) -> bool:
    """Whether a deny rule's patterns refuse one crossing, including the
    `UNBOUNDED` clause the capability leg has always carried. Named (item 468)
    so the gate, the `revl policy evaluate` dry-run and the recorded-history
    diff read one predicate rather than three spellings of it."""
    return _matches_any(token, patterns) or \
        (token == UNBOUNDED and UNBOUNDED in patterns)


def _pair_reach(rule: PairRule, reach: list[Reach]) \
        -> tuple[Reach, Reach] | None:
    """The two DISTINCT reaches a component holds that make `rule` fire, or
    None when it does not hold the pair (issue #2686).

    Each side is every reach matching that side's pattern; the first pair of
    distinct tokens is the violation. A component whose only match for both
    patterns is ONE token holds one capability, not the forbidden pair, so it
    is admitted. Gathering both sides first (rather than taking the first
    match of `first` and then looking for a different second) matters when a
    token matches both patterns: another token matching `first` alone can still
    pair with it."""
    firsts = [r for r in reach if _matches_any(r.token, (rule.first,))]
    seconds = [r for r in reach if _matches_any(r.token, (rule.second,))]
    for a in firsts:
        for b in seconds:
            if a.token != b.token:
                return a, b
    return None


def _composition_pair_reach(rule: CompositionPairRule,
                            reaches: dict[str, list[Reach]]) \
        -> tuple[tuple[str, Reach], tuple[str, Reach]] | None:
    """The two DISTINCT reaches, each with the component that holds it, that
    make a composition pair rule fire, or None when the whole emission set does
    not hold the pair (issue #2686, second slice).

    The set is the union of every component's reach, in the audit's component
    order, with no regard to realms: the composition is one boundary. As for
    `_pair_reach`, both sides are gathered first so a token matching both
    patterns cannot hide a different token matching only one."""
    firsts = [(name, r) for name, reach in reaches.items() for r in reach
              if _matches_any(r.token, (rule.first,))]
    seconds = [(name, r) for name, reach in reaches.items() for r in reach
               if _matches_any(r.token, (rule.second,))]
    for a in firsts:
        for b in seconds:
            if a[1].token != b[1].token:
                return a, b
    return None


def capability_verdict(policy: Policy, name: str, realms: frozenset[str],
                       token: str) -> str:
    """`"allow"` or `"deny"` for one component reaching one capability token,
    from the same predicates the capability leg of `evaluate` reads: every deny
    rule first (deny wins), then the closed allow-list a component or realm rule
    opens. A component no allow rule selects is unconstrained, which is what
    `_allow_for` returning None means. The caller owns what "undecided" is: a
    realm-scoped rule needs `realms`, which only a compiled composition has."""
    for rule in _deny_for(policy, name, realms):
        if _deny_matches(token, rule.patterns):
            return "deny"
    # issue #3656: the owner-set rule refuses the capability to every
    # component outside the owner glob, deny-list style.
    for rule in policy.only_rules:
        if not rule.selects(name) and _deny_matches(token, rule.patterns):
            return "deny"
    allow = _allow_for(policy, name, realms)
    if allow is not None and not _allowed(token, allow):
        return "deny"
    return "allow"


def _location(manifest: dict, name: str) -> tuple[str | None, int | None]:
    for entry in manifest.get("components") or []:
        if entry.get("name") == name:
            return entry.get("file"), None
    return None, None


def _reach_step(manifest: dict, name: str, reach: Reach) -> list[TraceStep]:
    """component -> the boundary it reaches, as a two-hop chain."""
    file, _ = _location(manifest, name)
    if reach.kind == "emission":
        detail = f"reaches `{reach.token}` via emission `{reach.via}`"
    elif reach.via and reach.via != reach.token:
        # item 247: a scoped extern's token is not its name, so the trace has
        # to name the host code the token was declared on — otherwise the
        # refusal says `db` and the reader cannot find `db` in the source.
        detail = f"reaches `{reach.token}` via host code `{reach.via}`"
    else:
        detail = f"reaches host code `{reach.token}`"
    tail = (reach.token if reach.token != UNBOUNDED
            else "* (an unnameable boundary)")
    return [
        TraceStep(name, "component", file, None, detail),
        TraceStep(tail, reach.kind, None, None, "boundary crossed",
                  () if reach.token == UNBOUNDED else (reach.token,)),
    ]


def _allow_for(policy: Policy, name: str, realms: frozenset[str]) \
        -> tuple[str, ...] | None:
    """The union of allow-patterns constraining a component, or None when no
    allow rule selects it (then it is unconstrained by allow-lists)."""
    allow: list[str] = []
    constrained = False
    for rule in policy.rules:
        if rule.allow and rule.selects(name, realms):
            constrained = True
            allow.extend(rule.patterns)
    return tuple(dict.fromkeys(allow)) if constrained else None


def _deny_for(policy: Policy, name: str, realms: frozenset[str]) -> list[Rule]:
    return [r for r in policy.rules
            if not r.allow and r.selects(name, realms)]


def _components(audit: dict) -> list[str]:
    return list((audit.get("boundary") or {}).keys())


# ------------------------------------------------ item 290: evidence evaluation

@dataclass(frozen=True)
class ClauseVerdict:
    """One evidence clause evaluated against a component's recorded facts — the
    unit both the gate (a failing clause becomes a `Violation`) and the
    `revl policy evaluate` report (every clause, pass and fail) read, so the
    dry-run can never disagree with the gate (§7, one comparison site)."""
    facet: str
    threshold: str
    fact: str                 # the recorded fact, e.g. "8/12 partial", "valid"
    passed: bool
    standing: str             # "verified" | "operator-run" | "self-attested"
    detail: str = ""          # extra note (hash mismatch, cannot-verify, ...)


@dataclass(frozen=True)
class RuleReport:
    """One evidence rule's verdict for one component: whether it selected the
    component, and every clause verdict when it did. `outcome` is None for a
    hard `requires evidence` rule and the operator's soft outcome for a
    `<outcome> on evidence` rule (issue #2753)."""
    scope: str
    selector: str
    origin: str | None
    self_attested: bool
    selected: bool
    clauses: tuple = ()
    outcome: str | None = None

    def failed(self) -> list:
        """Failing clauses of a HARD rule. A soft rule's failures are advisory
        and are read through `soft_failed`, so the gate can never refuse on
        one (issue #2753)."""
        if self.outcome is not None:
            return []
        return [c for c in self.clauses if not c.passed]

    def soft_failed(self) -> list:
        """Failing clauses of a SOFT rule (issue #2753); empty for a hard rule."""
        if self.outcome is None:
            return []
        return [c for c in self.clauses if not c.passed]


def _register_clause(token: str, actual: str | None, floor: str) -> "ClauseVerdict":
    """One capability token's register verdict against a `requires register`
    floor (item 309/290 §3.2). Reads 309's partial order via lower's
    `_register_satisfies`; a token with no idempotency claim (`actual is None`)
    fails every floor. The clause carries the token in `facet` so the violation
    names WHICH capability fell short."""
    from .lower import _register_satisfies  # noqa: PLC0415 — the partial order
    ok = _register_satisfies(actual, floor)
    fact = actual or "unregistered"
    return ClauseVerdict(f"register:{token}", floor, fact, ok, "verified",
                         "" if ok else f"{fact} is below the `{floor}` floor")


def _component_origin(audit: dict, origins, name: str) -> str | None:
    """A component's admission ORIGIN (`registry` for a registry-resolved
    admission, `source` for bare-source), recorded by the admission path and
    never asserted by the component (§3.2). Read from an explicit `origins` map
    or from `audit["origins"]`; absent when the admission path did not record
    one, in which case an origin-scoped `registry:` rule selects nothing (it
    never refuses first-party bare-source code by accident)."""
    if origins and name in origins:
        return origins[name]
    graph_origins = audit.get("origins")
    if isinstance(graph_origins, dict):
        return graph_origins.get(name)
    return None


def _evidence_rule_selects(rule: EvidenceRule, name: str,
                           realms: frozenset, reach_tokens: frozenset,
                           origin: str | None,
                           mcp_components: frozenset) -> bool:
    if rule.scope == "mcp":
        return name in mcp_components
    if rule.scope == "realm":
        return rule.selector in realms
    if rule.scope == "capability":
        return any(fnmatchcase(tok, rule.selector) for tok in reach_tokens
                   if tok != UNBOUNDED)
    # component: name glob, plus origin when the rule is origin-scoped
    if not fnmatchcase(name, rule.selector):
        return False
    if rule.origin is not None:
        return origin == rule.origin
    return True


def _sweep_counts(bundle) -> tuple[int, int, int]:
    """The raw (passed, steps, unreachable) a fault-sweep dossier records — read
    directly for the numeric form and the `unreachable == 0` check 290 adds on
    top of 293's grading (§3.1)."""
    dossier = getattr(bundle, "fault_sweep", None) if bundle else None
    counts = (dossier or {}).get("counts") or {} if isinstance(dossier, dict) else {}
    return (int(counts.get("passed") or 0), int(counts.get("steps") or 0),
            int(counts.get("unreachable") or 0))


def _clause_verdict(facet: str, threshold: str, assessment, bundle,
                    *, key_present: bool, standing: str,
                    att_detail: str) -> ClauseVerdict:
    """Evaluate one `<facet> <threshold>` clause against the graded assessment
    and the raw dossier counts. A hard predicate: missing evidence
    (`unavailable`) fails, no partial credit, fail-closed (§2)."""
    status = (assessment.facets.get(facet) if assessment else None) or "unavailable"

    if facet == "fault-sweep":
        passed_n, steps_n, unreachable_n = _sweep_counts(bundle)
        fact = (f"{passed_n}/{steps_n} {status}" if bundle
                and getattr(bundle, "fault_sweep", None) is not None
                else "unavailable")
        if unreachable_n:
            fact += f" ({unreachable_n} unreachable)"
        if threshold == "full":
            ok = status == "full" and unreachable_n == 0
        else:                                   # "N/N"
            floor = int(threshold.split("/")[0])
            ok = (steps_n >= floor and passed_n == steps_n and steps_n > 0
                  and unreachable_n == 0)
        detail = ("some swept effects were unreachable to the scheme"
                  if unreachable_n and status == "full" else "")
        return ClauseVerdict(facet, threshold, fact, ok, standing, detail)

    if facet == "attestation":
        if threshold == "valid":
            if status == "present" and not key_present:
                return ClauseVerdict(
                    facet, threshold, "present (unverified)", False, "self-attested",
                    "cannot verify is not valid — pass a verification key (--key)")
            ok = status == "valid"
            return ClauseVerdict(facet, threshold, status, ok,
                                 "verified" if ok else standing, att_detail)
        # "present"
        ok = status in ("valid", "present")
        return ClauseVerdict(facet, threshold, status, ok,
                             "verified" if status == "valid" else standing,
                             att_detail if not ok else "")

    if facet == "publisher":
        ok = status == "trusted"
        return ClauseVerdict(facet, threshold, status, ok, "verified", "")

    if facet == "inverse-roundtrip":
        ok = status == "pass"
        return ClauseVerdict(facet, threshold, status, ok, standing, "")

    if facet == "gauntlet":
        ok = (status == "admissible" if threshold == "admissible"
              else status in ("admissible", "present"))
        return ClauseVerdict(facet, threshold, status, ok, standing, "")

    if facet == "capabilities":
        ok = status == "present"
        return ClauseVerdict(facet, threshold, status, ok, "verified", "")

    if facet == "strength":
        # issue #2804: the fact is the statement an approver reads, with the
        # count and bound the sample supports, never the bare tag.
        from .registry import strength_statement  # noqa: PLC0415
        ok = (status == "exact" if threshold == "exact"
              else status in ("sampled", "exact"))
        fact = strength_statement(getattr(bundle, "promotion", None))
        return ClauseVerdict(facet, threshold, fact, ok, standing, "")

    return ClauseVerdict(facet, threshold, status, False, standing, "")


def _rule_reports(policy: Policy, audit: dict, mcp_components: frozenset,
                  *, evidence, origins, trusted_publishers, key,
                  evidence_ir, recompute=False, recompute_ir=None,
                  recompute_gauntlet=None, recompute_producer=None) -> dict:
    """The single comparison site: every evidence rule against every component,
    every clause verdict (pass and fail). `evaluate` turns a HARD rule's failing
    clauses into violations; a soft rule's failing clauses are advisory and feed
    the graded outcome instead (issue #2753). `revl policy evaluate` renders the
    whole thing. Register rules are reported alongside (slice 1: a `declared`
    floor is met by every selected component; higher floors are parse-rejected
    until 309's ledger).

    Returns {component: {"evidence": [RuleReport], "registers": [RuleReport]}}.

    Slice 3 (`--recompute`, §4): when `recompute` is set, the operator's OWN
    local producers are run against each component in `recompute_ir` (plus the
    caller-supplied cold gauntlet dossier `recompute_gauntlet`) and the facets
    they yield OVERLAY the published bundle before grading. Those facets are
    marked `recomputed` (standing) — operator-run at evaluation time, rooted by
    construction (§6.3); facets no local producer ran stay as the published
    bundle carried them and keep their published standing.
    """
    from . import registry as reg  # noqa: PLC0415 — lazy, pulls the compiler
    evidence = evidence or {}
    key_bytes = bytes(key) if key is not None else None
    trusted = frozenset(trusted_publishers or ())
    manifest = audit.get("manifest") or {}
    # item 309/290 §3.2: the per-capability-token register floor input.
    cap_registers = audit.get("capability_registers") or {}
    out: dict = {}
    for name in _components(audit):
        realms = component_realms(manifest, name)
        reach_tokens = frozenset(r.token for r in component_reach(audit, name))
        origin = _component_origin(audit, origins, name)
        bundle = evidence.get(name)
        recomputed_facets: frozenset = frozenset()
        if recompute and recompute_ir is not None and name in recompute_ir:
            if recompute_producer is None:
                raise ValueError(
                    "recompute needs `recompute_producer`: pass "
                    "revl.evidence_recompute.recompute_component")
            bundle, recomputed_facets = recompute_producer(
                recompute_ir[name], name, bundle,
                gauntlet_dossier=recompute_gauntlet)
        assessment = None
        att_detail = ""
        ev_reports: list[RuleReport] = []
        reg_reports: list[RuleReport] = []
        for rule in policy.evidence_rules:
            selected = _evidence_rule_selects(
                rule, name, realms, reach_tokens, origin, mcp_components)
            if not selected:
                ev_reports.append(RuleReport(rule.scope, rule.selector,
                                             rule.origin, rule.self_attested,
                                             False, (), rule.outcome))
                continue
            if assessment is None:
                b = bundle if bundle is not None else reg.EvidenceBundle()
                assessment = reg.assess_evidence(
                    b, key=key_bytes, ir=(evidence_ir or {}).get(name),
                    trusted_publishers=trusted)
                mismatch = reg.binding_mismatch(getattr(b, "attestation", None), b)
                if mismatch is not None:
                    att_detail = (f"dossier `{mismatch}` does not hash to the "
                                  f"signed binding — forged or copied")
                elif assessment.facets.get("attestation") == "invalid":
                    att_detail = "attestation signature does not verify"
            has_valid_attest = any(
                f == "attestation" and t == "valid" for f, t in rule.require)
            clauses = []
            for facet, threshold in rule.require:
                if facet in recomputed_facets:
                    # §4/§6.3: run locally against the component in hand, so
                    # rooted in the operator's own run — marked `recomputed`.
                    standing = "recomputed"
                elif facet in _SELF_ATTESTING_FACETS:
                    if facet == "gauntlet" and rule.scope == "mcp":
                        standing = "operator-run"
                    elif facet == "strength":
                        # issue #2804: verified only when the signed payload
                        # names the promotion. A valid attestation that never
                        # bound it vouches for nothing about it.
                        standing = ("verified"
                                    if assessment.verified.get("strength")
                                    else "self-attested")
                    elif (has_valid_attest
                          and assessment.facets.get("attestation") == "valid"):
                        standing = "verified"
                    else:
                        standing = "self-attested"
                else:
                    standing = "verified"
                clauses.append(_clause_verdict(
                    facet, threshold, assessment,
                    bundle if bundle is not None else reg.EvidenceBundle(),
                    key_present=key_bytes is not None, standing=standing,
                    att_detail=att_detail))
            ev_reports.append(RuleReport(rule.scope, rule.selector, rule.origin,
                                         rule.self_attested, True,
                                         tuple(clauses), rule.outcome))
        for rrule in policy.register_rules:
            # item 309 §3.2: read the per-token register off the audit's
            # `capability_registers` map (built from the IR's declared registers,
            # WEAKEST-wins per token) and refuse a selected token whose register
            # is below the floor, under 309's order (`declared < keyed < read`;
            # `strong` names any register above the trust-me floor).
            matched = [tok for tok in reach_tokens
                       if tok != UNBOUNDED and fnmatchcase(tok, rrule.capability)]
            selected = bool(matched)
            clauses = tuple(
                _register_clause(tok, cap_registers.get(tok), rrule.at_least)
                for tok in sorted(matched))
            reg_reports.append(RuleReport("capability", rrule.capability, None,
                                          False, selected, clauses))
        out[name] = {"evidence": ev_reports, "registers": reg_reports}
    return out


def _evidence_violations(policy: Policy, reports: dict, manifest: dict,
                         profile=None) -> list[Violation]:
    """Turn every failing evidence clause into a refuse-only `Violation`."""
    violations: list[Violation] = []
    for name, entry in reports.items():
        for report in entry["evidence"]:
            if not report.selected:
                continue
            for clause in report.failed():
                violations.append(
                    _evidence_violation(manifest, name, report, clause, profile))
    return violations


def _teardown_violations(policy: Policy, audit: dict, manifest: dict) \
        -> list[Violation]:
    """Refuse a composition whose recovery surface contains an entry below the
    strongest `requires idempotent-teardown` floor (item 309 §"question 4",
    point 3). Document-global: a single below-floor inverse/emission fails
    admission, so unattended recovery auto-replays only what the floor permits."""
    from .lower import _REGISTER_RANK, _register_satisfies  # noqa: PLC0415
    floor = max((r.strength for r in policy.teardown_rules),
                key=lambda s: _REGISTER_RANK.get(s, 0))
    violations: list[Violation] = []
    for entry in audit.get("recovery_surface") or []:
        register = entry.get("register")
        if _register_satisfies(register, floor):
            continue
        name = entry.get("name")
        kind = entry.get("kind")
        fact = register or "unregistered (fenced)"
        message = (
            f"policy violation: {kind} `{name}` has register `{fact}`, below the "
            f"required `idempotent-teardown` strength `{floor}` — admission "
            f"refused (unattended-recovery floor, item 309). Declare `undo "
            f"idempotent` or add an `idempotent(key: ...)` so recovery can "
            f"auto-replay it")
        steps = [
            TraceStep(name, "extern", None, None,
                      f"{kind}: register `{fact}`"),
            TraceStep(f"idempotent-teardown {floor}", "teardown", None, None,
                      "required strength floor", (name,)),
        ]
        why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                       steps=steps)
        violations.append(Violation("teardown", name, name, message, why))
    return violations


def _register_violations(policy: Policy, reports: dict, manifest: dict) \
        -> list[Violation]:
    """Turn every failing register clause into a refuse-only `Violation` (item
    309/290 §3.2). A `capability <glob> requires register <level>` floor refuses
    a selected capability token whose declaration register is below the floor
    under 309's partial order."""
    violations: list[Violation] = []
    for name, entry in reports.items():
        for report in entry["registers"]:
            if not report.selected:
                continue
            for clause in report.failed():
                file, _ = _location(manifest, name)
                token = clause.facet.split(":", 1)[-1]
                message = (
                    f"policy violation: capability `{token}` on `{name}` has "
                    f"register `{clause.fact}`, below the required "
                    f"`{clause.threshold}` floor — admission refused "
                    f"(declaration-strength floor, item 309/290 §3.2). Declare "
                    f"`undo idempotent` or an `idempotent(key: ...)` so the "
                    f"register meets the floor")
                steps = [
                    TraceStep(name, "component", file, None,
                              f"register:{token}: recorded `{clause.fact}`"),
                    TraceStep(f"register {clause.threshold}", "register", None,
                              None, "required floor", (token,)),
                ]
                why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                               steps=steps)
                violations.append(
                    Violation("register", name, token, message, why))
    return violations


def _inert_evidence_selectors(policy: Policy, reports: dict) -> list:
    """Evidence/register rules that select NO component in the audit graph
    (item 249's inert-taint precedent, §7). Returned for the report body and
    JSON, never a silent nothing."""
    selected_ev = set()
    selected_reg = set()
    for entry in reports.values():
        for i, r in enumerate(entry["evidence"]):
            if r.selected:
                selected_ev.add(i)
        for i, r in enumerate(entry["registers"]):
            if r.selected:
                selected_reg.add(i)
    inert = []
    for i, rule in enumerate(policy.evidence_rules):
        if i not in selected_ev:
            inert.append(("evidence", rule))
    for i, rule in enumerate(policy.register_rules):
        if i not in selected_reg:
            inert.append(("register", rule))
    return inert


# ------------------------------- item 290 slice 2: the resolve-side prediction

#: The rule families whose SELECTION is a property of the assembled composition
#: rather than of a candidate standing alone, so `predict_refusals` cannot
#: evaluate them and says so instead of reporting them as "not selected"
#: (§5, "the marker is a courtesy prediction computed by the same evaluator").
#:
#: * `realm` — a realm placement is written by the composition that isolates the
#:   component; a candidate in a registry sits in no realm.
#: * `capability` — an evidence or register rule scoped by capability selects on
#:   the G8 REACH of the linked graph. A registry entry carries only its
#:   publisher's `index.json` claim about its capabilities, and §5's own
#:   assumption list says that claim is not cross-checked unless the registry was
#:   verified. Predicting reach from a claim would be predicting from the one
#:   input the gate refuses to trust.
#: * `mcp` — whether a component is MCP-admitted is a property of the session
#:   that admits it, decided after resolve returns.
_UNPREDICTABLE_SCOPES = frozenset({"realm", "capability", "mcp"})


def unpredicted_rules(policy: Policy) -> list[str]:
    """Every rule in `policy` that `predict_refusals` cannot evaluate about a
    candidate standing alone, rendered as written (item 290 §5).

    This list is what keeps an empty `wouldBeRefused` from reading as an
    approval: these rules refuse on their own, at the gate, on inputs a resolve
    does not have. It is a property of the POLICY, not of any candidate, so it is
    reported once per resolve rather than per candidate."""
    # `_rule_line` renders a rule off a REPORT, so an unevaluated rule is given
    # its own `require` clauses verbatim (`passed` is never read by the renderer)
    # — the line reads exactly as written in the policy file, facets included.
    out = [_rule_line(RuleReport(
               rule.scope, rule.selector, rule.origin, rule.self_attested, False,
               tuple(ClauseVerdict(f, t, "", False, "") for f, t in rule.require),
               rule.outcome))
           for rule in policy.evidence_rules
           if rule.scope in _UNPREDICTABLE_SCOPES and rule.outcome is None]
    out += [f"capability {rule.capability} requires register {rule.at_least}"
            for rule in policy.register_rules]
    out += [f"requires idempotent-teardown(strength: {rule.strength})"
            for rule in policy.teardown_rules]
    # issue #2686: a pair rule reads the component's whole reach, which a
    # single candidate standing alone does not carry into `predict_refusals`.
    out += [rule.to_dsl() for rule in policy.pair_rules]
    # the composition form reads every OTHER component's reach as well.
    out += [rule.to_dsl() for rule in policy.composition_pair_rules]
    # issue #3656: an owner-set rule reads the candidate's own reach against
    # the owner glob, which a candidate standing alone does not carry into
    # `predict_refusals`.
    out += [rule.to_dsl() for rule in policy.only_rules]
    return out


def predict_refusals(policy: Policy, name: str, *,
                     evidence_bundle=None, evidence_ir: dict | None = None,
                     key=None, trusted_publishers=frozenset()) -> dict:
    """Predict which of `policy`'s evidence rules ALREADY refuse `name` on the
    evidence it publishes today — item 290 §5's resolve-side `wouldBeRefused`
    marker, so an agent does not pick a top-ranked candidate the gate bounces.

    Two properties this function exists to hold, and how it holds them:

    **It never refuses.** It returns data and nothing else: no exception on a
    failing clause, no filtering, no reordering. `resolve` attaches the result to
    a candidate it has already ranked, and the ranking is computed before this
    runs and is not read back. The only path from here to a refusal is the gate
    itself, re-evaluating the assembled composition through `evaluate`.

    **Its silence is never an approval.** A prediction is ONE-SIDED: a
    `wouldBeRefused` entry says the gate refuses this candidate on facts that are
    already recorded, and an EMPTY list says only that no component-scoped
    evidence rule refuses it *on those facts*. It cannot say the gate will admit,
    for three separate reasons, all of them reported rather than assumed:

    1. `unpredicted` names every rule this call could not evaluate — the
       `_UNPREDICTABLE_SCOPES` families plus the register and idempotent-teardown
       floors, which read the audit graph's per-token registers and recovery
       surface. Those rules refuse on their own and are not covered here.
    2. The gate evaluates the ASSEMBLED composition. Realms, reach, G2 key
       collisions and the operator's own key/trust set are inputs resolve does
       not have, and every one of them can turn an admit into a refusal.
    3. The evidence graded here is the candidate's PUBLISHED bundle. §4's
       `--recompute` re-derives facets locally, and a recomputed fact may be
       worse than the published one.

    Returns ``{"wouldBeRefused": [...], "unpredicted": [...]}``. Each
    `wouldBeRefused` entry is one FAILING clause: the rule line as written, the
    facet, its threshold, the recorded fact, the clause's standing, and any
    detail (a hash mismatch, a cannot-verify). The verdicts come from
    `_rule_reports`, the same single comparison site the gate and
    `revl policy evaluate` read, so a prediction can never disagree with the
    gate on a fact both of them can see.
    """
    from . import registry as reg  # noqa: PLC0415 — lazy, pulls the compiler

    unpredicted = unpredicted_rules(policy)
    # A soft rule never refuses, so it is neither predictable as a refusal nor
    # an unpredicted refusal (issue #2753). It is graded by `policy evaluate`.
    predictable = [r for r in policy.evidence_rules
                   if r.scope not in _UNPREDICTABLE_SCOPES
                   and r.outcome is None]
    if not predictable:
        return {"wouldBeRefused": [], "unpredicted": unpredicted}

    # The candidate stands alone: one component, admitted from a registry (which
    # is what an origin-scoped `component registry:*` rule selects on), no realm
    # placement and no reach — the three inputs `_UNPREDICTABLE_SCOPES` withholds
    # from the rules that would read them. `capability_registers` is left absent
    # for the same reason, and no register rule is evaluated below.
    stub = Policy(evidence_rules=tuple(predictable))
    audit = {"boundary": {name: {}}, "manifest": {}, "origins": {name: "registry"}}
    reports = _rule_reports(
        stub, audit, frozenset(),
        evidence={name: evidence_bundle if evidence_bundle is not None
                  else reg.EvidenceBundle()},
        origins={name: "registry"},
        trusted_publishers=frozenset(trusted_publishers or ()),
        key=key, evidence_ir={name: evidence_ir} if evidence_ir else {})

    refused = []
    for report in reports[name]["evidence"]:
        if not report.selected:
            continue
        for clause in report.failed():
            refused.append({
                "rule": _rule_line(report),
                "facet": clause.facet,
                "threshold": clause.threshold,
                "fact": clause.fact,
                "standing": clause.standing,
                **({"detail": clause.detail} if clause.detail else {}),
            })
    return {"wouldBeRefused": refused, "unpredicted": unpredicted}


def evaluate(policy: Policy, audit: dict,
             mcp_components: frozenset[str] | set[str] | None = None,
             *, evidence: dict | None = None,
             origins: dict | None = None,
             trusted_publishers=frozenset(), key=None,
             evidence_ir: dict | None = None,
             recompute: bool = False, recompute_ir: dict | None = None,
             recompute_gauntlet: dict | None = None,
             recompute_producer=None,
             profile=None) \
        -> list[Violation]:
    """Evaluate `policy` against an audit graph — the whole gate decision.

    Returns every `Violation`; an empty list is a clean pass. `mcp_components`
    are the components admitted through the MCP session, to which the sandbox
    (`mcp_allow`) profile applies.

    Item 290 grows the signature with the evidence inputs, all defaulting empty
    so an evidence-free policy evaluates BYTE-IDENTICALLY to before: `evidence`
    is the per-component `{name: EvidenceBundle}`, `origins` the per-component
    admission origin (`registry`/`source`), `trusted_publishers` the operator
    trust set, `key` the attestation verification key, and `evidence_ir` the
    per-component rebuilt IR an `attestation valid` clause verifies against.

    Slice 3 (`--recompute`, §4): with `recompute` set and `recompute_ir` a
    per-component `{name: ir}` map, the operator's own local producers are run
    against each component and OVERLAY the published evidence before grading, so
    the gate and `revl policy evaluate` threshold the freshly recomputed facts;
    `recompute_gauntlet` is the caller-supplied cold gauntlet dossier. All three
    default off, so an ordinary evaluation is byte-identical to before. The
    producer that runs the program is passed in as `recompute_producer`
    (`revl.evidence_recompute.recompute_component`), so this module, which the
    compiler imports, never imports the runtime (issue #1780).
    """
    mcp_components = frozenset(mcp_components or ())
    manifest = audit.get("manifest") or {}
    violations: list[Violation] = []

    for name in _components(audit):
        realms = component_realms(manifest, name)
        reach = component_reach(audit, name)
        allow = _allow_for(policy, name, realms)
        denies = _deny_for(policy, name, realms)
        sandbox = policy.mcp_allow if name in mcp_components else None

        for r in reach:
            # deny-lists refuse regardless of any allow (deny wins)
            for rule in denies:
                if _deny_matches(r.token, rule.patterns):
                    violations.append(
                        _deny_violation(manifest, name, r, rule, profile))
            # issue #3656: the owner-set rule — only the components matching
            # the glob may reach the patterns; any other component reaching
            # one is refused, named with the rule and its chain.
            for rule in policy.only_rules:
                if not rule.selects(name) \
                        and _deny_matches(r.token, rule.patterns):
                    violations.append(
                        _only_violation(manifest, name, r, rule, profile))
            # a closed component/realm allow-list
            if allow is not None and not _allowed(r.token, allow):
                violations.append(
                    _allow_violation(manifest, name, r, allow, "capability",
                                     profile))
            # the MCP / agent sandbox allow-list
            if sandbox is not None and not _allowed(r.token, sandbox):
                violations.append(
                    _allow_violation(manifest, name, r, sandbox, "mcp-sandbox",
                                     profile))

        # issue #2686: the per-component pair rule. Each capability may be
        # reached alone; a component matched by the selector that reaches BOTH
        # distinct capabilities the rule names is refused. Read over the same
        # reach set the allow/deny legs above just used.
        for rule in policy.pair_rules:
            if not rule.selects(name):
                continue
            pair = _pair_reach(rule, reach)
            if pair is not None:
                violations.append(
                    _pair_violation(manifest, name, rule, pair[0], pair[1]))

        # item 249, Slice C: a forbidden taint downgrade. Read the origins this
        # component declassifies off the `declassify:` audit surface and refuse
        # any a matching `may not declassify` rule forbids.
        taint = ((audit.get("boundary") or {}).get(name) or {}).get("taint", {})
        if policy.declassify_rules:
            for origin in taint.get("declassify") or []:
                for rule in policy.declassify_rules:
                    if rule.selects(name, realms) and \
                            _matches_any(origin, rule.patterns):
                        violations.append(
                            _declassify_violation(manifest, name, origin, rule))

        # item 249, Slice C (C2): an endorse under a `capability
        # declassify.<origin> requires approval` rule must carry a covering
        # `Approval[declassify.<origin>]` edge — the third declassifier, on the
        # landed item-246 surface. The endorse's approval edge is recorded on
        # its declassify record (`approved`).
        if policy.approval_rules:
            for record in taint.get("declassify_records") or []:
                origin = record.get("origin")
                token = f"declassify.{origin}"
                rule = policy.approval_rule_for(token)
                if rule is None:
                    continue
                approved = record.get("approved")
                if approved is None or not _approval_edge_covers(approved, token):
                    violations.append(
                        _declassify_approval_violation(manifest, name, origin,
                                                       token))

        # item 249, Slice D (D2): the policy-gated tier. A component that carries
        # `origin` taint to an emission AND reaches a forbidden capability is the
        # exfiltration edge; refuse it unless the flow is approval-covered under a
        # `without approval` rule. Coarse component-scoped (the design's sound
        # fallback), read off the `taint:` tokens and the same reach graph.
        if policy.taint_flow_rules:
            reached = taint.get("reaches") or []
            approvals = taint.get("reach_approvals") or []
            for rule in policy.taint_flow_rules:
                if rule.origin not in reached:
                    continue
                for r in reach:
                    if not _matches_any(r.token, rule.patterns):
                        continue
                    if rule.without_approval and \
                            any(_approval_edge_covers(a, r.token) for a in approvals):
                        continue
                    violations.append(
                        _taint_flow_violation(manifest, name, rule, r))

    if policy.tenants_isolated:
        violations.extend(_tenant_violations(audit, manifest))

    # issue #2686, second slice: the composition-wide pair rule, over the union
    # of every component's reach (the whole emission set), realm blind.
    if policy.composition_pair_rules:
        reaches = {name: component_reach(audit, name)
                   for name in _components(audit)}
        for rule in policy.composition_pair_rules:
            pair = _composition_pair_reach(rule, reaches)
            if pair is not None:
                violations.append(
                    _composition_pair_violation(manifest, rule, *pair))

    # item 309: the unattended-recovery floor over the recovery surface.
    if policy.teardown_rules:
        violations.extend(_teardown_violations(policy, audit, manifest))

    # item 290: the confidence/evidence admission rules. Refuse-only and
    # additive — a policy with no evidence/register rules skips this entirely and
    # the result is byte-identical to before. The reports are the single
    # comparison site `revl policy evaluate` also reads (§7).
    if policy.evidence_rules or policy.register_rules:
        reports = _rule_reports(
            policy, audit, mcp_components, evidence=evidence, origins=origins,
            trusted_publishers=trusted_publishers, key=key,
            evidence_ir=evidence_ir, recompute=recompute,
            recompute_ir=recompute_ir, recompute_gauntlet=recompute_gauntlet,
            recompute_producer=recompute_producer)
        violations.extend(_evidence_violations(policy, reports, manifest,
                                               profile))
        violations.extend(_register_violations(policy, reports, manifest))

    # item 249, Finding 3: a taint policy rule over an audit with NO taint surface
    # is inert — the derived-source walk is off (an unannotated, no-profile
    # program), so the rule mints nothing and matches nothing. Warn loudly so an
    # operator is not lulled by a rule that protects nothing.
    _warn_if_taint_rules_are_inert(policy, audit)
    _warn_if_deny_rules_are_inert(policy, audit)
    _warn_if_pair_rules_are_inert(policy, audit)
    _warn_if_composition_pair_rules_are_inert(policy, audit)
    _warn_if_only_rules_are_inert(policy, audit)
    return violations


def _warn_if_taint_rules_are_inert(policy: Policy, audit: dict) -> None:
    if not (policy.taint_flow_rules or policy.declassify_rules):
        return
    for stats in (audit.get("boundary") or {}).values():
        taint = stats.get("taint") or {}
        if taint.get("reaches") or taint.get("declassify"):
            return  # a real taint surface exists; the rules can match
    origins = sorted(
        {rule.origin for rule in policy.taint_flow_rules}
        | {pat for rule in policy.declassify_rules for pat in rule.patterns})
    warnings.warn(
        "taint policy rule(s) naming ["
        + ", ".join(origins)
        + "] match nothing: this composition carries no taint surface, so the "
          "rule protects nothing. Derived taint sources are OFF unless the "
          "program is annotated (`Untrusted[T]`) or compiled with `--taint-strict` "
          "(the untrusted-author profile turns it on). An inert rule is not a "
          "protecting one (item 249).",
        InertTaintPolicyWarning, stacklevel=2)


def _warn_if_deny_rules_are_inert(policy: Policy, audit: dict) -> None:
    """Issue #1984, the enforce-time half. A deny token that cannot match is
    refused at parse time; a WELL-FORMED glob that matches nothing is still a
    deny-list that protects nothing, and it is indistinguishable from a clean
    pass. Warn when a rule selected a component in THIS audit and no reach of
    that component matched any of its patterns.

    A rule that selects no component here says nothing — that is a policy
    written for other compositions, not an inert one."""
    denies = [rule for rule in policy.rules if not rule.allow]
    if not denies:
        return
    manifest = audit.get("manifest") or {}
    names = _components(audit)
    reaches = {name: component_reach(audit, name) for name in names}
    for rule in denies:
        selected = [name for name in names
                    if rule.selects(name, component_realms(manifest, name))]
        if not selected:
            continue
        if any(_deny_matches(reach.token, rule.patterns)
               for name in selected for reach in reaches[name]):
            continue
        subject = (f"component {rule.selector}" if rule.scope == "component"
                   else f"realm {rule.selector}")
        warnings.warn(
            f"`{subject} may not reach {', '.join(rule.patterns)}` denies "
            f"nothing: it selected [{', '.join(selected)}], and no reach of "
            f"that component matches. Check the pattern against the reach "
            f"surface (`revl audit`), or write the bound as a closed "
            f"allow-list (`may reach ...`), which fails closed. An inert "
            f"deny-list is not a protecting one (issue #1984).",
            InertDenyPolicyWarning, stacklevel=2)


def _warn_if_pair_rules_are_inert(policy: Policy, audit: dict) -> None:
    """Issue #2686's half of the issue-#1984 fail-open. A pair rule protects
    only when ONE component reaches both capabilities. Two well-formed patterns
    can each match a reach somewhere and still never meet in one component, and
    such a rule enforces exactly like a clean pass. Warn when a rule selected a
    component in THIS audit and no selected component holds the pair.

    A rule that selects no component here says nothing. That is a policy
    written for other compositions, not an inert one."""
    if not policy.pair_rules:
        return
    names = _components(audit)
    reaches = {name: component_reach(audit, name) for name in names}
    for rule in policy.pair_rules:
        selected = [name for name in names if rule.selects(name)]
        if not selected:
            continue
        if any(_pair_reach(rule, reaches[name]) for name in selected):
            continue
        warnings.warn(
            f"`{rule.to_dsl()}` refuses nothing: it selected "
            f"[{', '.join(selected)}], and no selected component reaches both "
            f"`{rule.first}` and `{rule.second}`. Check the patterns against "
            f"the reach surface (`revl audit`). An inert pair rule is not a "
            f"protecting one (issue #2686).",
            InertPairPolicyWarning, stacklevel=2)


def _warn_if_composition_pair_rules_are_inert(policy: Policy,
                                               audit: dict) -> None:
    """The composition form of `_warn_if_pair_rules_are_inert` (issue #2686).
    A composition pair rule selects every component, so it is inert in this
    audit exactly when the union of all reaches holds no pair of distinct
    tokens matching its two patterns, which enforces like a clean pass. A
    composition with no components says nothing: there is nothing to read."""
    if not policy.composition_pair_rules:
        return
    names = _components(audit)
    if not names:
        return
    reaches = {name: component_reach(audit, name) for name in names}
    for rule in policy.composition_pair_rules:
        if _composition_pair_reach(rule, reaches) is not None:
            continue
        warnings.warn(
            f"`{rule.to_dsl()}` refuses nothing: no pair of distinct "
            f"reaches across [{', '.join(names)}] matches `{rule.first}` and "
            f"`{rule.second}`. Check the patterns against the reach surface "
            f"(`revl audit`). An inert pair rule is not a protecting one "
            f"(issue #2686).",
            InertPairPolicyWarning, stacklevel=2)


def _warn_if_only_rules_are_inert(policy: Policy, audit: dict) -> None:
    """The owner-set form of `_warn_if_deny_rules_are_inert` (issue #3656). An
    `only component <glob> may reach <cap>` rule protects only when a NON-owner
    component reaches the capability. When every component reaching it is an
    owner, the rule enforces exactly like a clean pass. Warn in that case —
    an inert owner-set rule is not a protecting one (issue #1984)."""
    if not policy.only_rules:
        return
    names = _components(audit)
    reaches = {name: component_reach(audit, name) for name in names}
    for rule in policy.only_rules:
        non_owners = [name for name in names if not rule.selects(name)]
        if not non_owners:
            continue
        if any(_deny_matches(reach.token, rule.patterns)
               for name in non_owners for reach in reaches[name]):
            continue
        warnings.warn(
            f"`{rule.to_dsl()}` refuses nothing: no component outside "
            f"`{rule.selector}` reaches any of [{', '.join(rule.patterns)}]. "
            f"Check the patterns against the reach surface (`revl audit`). An "
            f"inert owner-set rule is not a protecting one (issue #3656).",
            InertOnlyPolicyWarning, stacklevel=2)


def _allow_violation(manifest: dict, name: str, reach: Reach,
                     allow: tuple[str, ...], kind: str,
                     profile=None) -> Violation:
    permitted = ", ".join(allow) or "nothing"
    if kind == "mcp-sandbox":
        head = (f"agent-sandbox violation: component `{name}` was admitted "
                f"through the MCP session, whose sandbox permits [{permitted}], "
                f"but it reaches `{reach.token}`")
    else:
        head = (f"policy violation: component `{name}` may reach only "
                f"[{permitted}], but it reaches `{reach.token}`")
    detail = (f"via emission `{reach.via}`" if reach.kind == "emission"
              else "through host code")
    message = f"{head} {detail} — admission refused (boundary policy, item 33)"
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=_reach_step(manifest, name, reach))
    nav = _reach_navigate(reach, kind, allow, profile)
    return Violation(kind, name, reach.token, message, why, navigate=nav)


def _deny_violation(manifest: dict, name: str, reach: Reach,
                    rule: Rule, profile=None) -> Violation:
    where = (f"realm `{rule.selector}`" if rule.scope == "realm"
             else f"components matching `{rule.selector}`")
    detail = (f"via emission `{reach.via}`" if reach.kind == "emission"
              else "through host code")
    message = (f"policy violation: {where} may not reach "
               f"[{', '.join(rule.patterns)}], but `{name}` reaches "
               f"`{reach.token}` {detail} — admission refused "
               f"(boundary policy, item 33)")
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=_reach_step(manifest, name, reach))
    nav = _deny_navigate(reach, rule, profile)
    return Violation("deny", name, reach.token, message, why, navigate=nav)


def _pair_violation(manifest: dict, name: str, rule: PairRule,
                    first: Reach, second: Reach) -> Violation:
    """A component holding both capabilities of a pair rule (issue #2686).

    The message names the rule, the component and both capabilities; the
    why-trace is the two reach chains as co-equal exhibits (a SET, not a path:
    neither reach causes the other)."""
    message = (f"policy violation: components matching `{rule.selector}` may "
               f"not reach `{rule.first}` together with `{rule.second}`, but "
               f"`{name}` reaches both `{first.token}` and `{second.token}`: "
               f"one component holding the pair is forbidden; admission "
               f"refused (boundary policy, issue #2686)")
    steps = _reach_step(manifest, name, first) + _reach_step(manifest, name,
                                                             second)
    why = WhyTrace(kind="policy-authority", subject=name, shape=SET,
                   steps=steps)
    return Violation("pair", name, f"{first.token} + {second.token}",
                     message, why)


def _composition_pair_violation(manifest: dict, rule: CompositionPairRule,
                                first: tuple[str, Reach],
                                second: tuple[str, Reach]) -> Violation:
    """The composition holding both capabilities of a composition pair rule
    (issue #2686, second slice).

    The message names the rule, both capabilities and the component that
    reaches each (the same component twice when one holds both); the why-trace
    is the two reach chains as co-equal exhibits, each from its own component.
    `Violation.component` is the holder of the first capability, the way the
    tenant refusal names its first tenant."""
    (a_name, a_reach), (b_name, b_reach) = first, second
    message = (f"policy violation: the composition may not reach "
               f"`{rule.first}` together with `{rule.second}`, but it reaches "
               f"`{a_reach.token}` through `{a_name}` and `{b_reach.token}` "
               f"through `{b_name}`: the composition holds the forbidden "
               f"pair; admission refused (boundary policy, issue #2686)")
    steps = (_reach_step(manifest, a_name, a_reach)
             + _reach_step(manifest, b_name, b_reach))
    why = WhyTrace(kind="policy-authority", subject=a_name, shape=SET,
                   steps=steps)
    return Violation("composition-pair", a_name,
                     f"{a_reach.token} + {b_reach.token}", message, why)


# ------------------------------------------------ item 274: navigable refusals
#
# The boundary-policy family's nearest-allowed, derived from the rule that fired
# and the reach that missed — never advisory prose (design §2.2). Every marker
# obeys the HIGH restriction: a reach set is a STATIC fact at the refusal site
# (the audit graph is already computed), so dropping the reach is
# `clears-this-gate`; a policy edit is operator-enacted and therefore always
# `candidate` (the operator decision the compiler does not hold). The record is
# redacted to the single collapsed verdict under the untrusted-author profile.

def _reach_navigate(reach: Reach, kind: str, allow: tuple[str, ...],
                    profile) -> dict:
    """A capability/sandbox allow-list refusal: re-route to an in-policy
    capability, drop the reach, or (operator) extend the allow rule."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, additive
    family = "mcp-sandbox" if kind == "mcp-sandbox" else "policy-capability"
    named_allowed = [t for t in allow if t != UNBOUNDED]
    alts = []
    if named_allowed:
        # re-route: the allowed set is already in hand. Author-enactable, but
        # whether an in-policy capability does the job is a judgment the compiler
        # does not hold, so `candidate`, not `clears`.
        alts.append(nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=(f"re-route to an in-policy capability instead: this "
                    f"component may reach [{', '.join(named_allowed)}]"),
            ref=named_allowed[0]))
    # drop the reach: removing the emission/host edge removes `token` from the
    # reach set, which clears THIS gate by construction (the reach is a static
    # fact at the refusal site — immutable operand, so `clears-this-gate`).
    drop_where = ("the emission" if reach.kind == "emission" else "the host-code")
    alts.append(nav.alternative(
        enacts=nav.ENACTS_AUTHOR,
        action=(f"drop the reach: remove {drop_where} edge that reaches "
                f"`{reach.token}` (the why-trace names it)"),
        ref=reach.token, clears=True))
    # the nearest policy edit: extend the matched allow rule with the token.
    # Operator-enacted (design §2.2), always `candidate` — never predicts
    # approval, and an operator alternative is never author-enactable.
    alts.append(nav.alternative(
        enacts=nav.ENACTS_OPERATOR,
        action=(f"extend the matched `may reach` allow rule with `{reach.token}` "
                f"(a 251-style candidate, referenced not applied)"),
        ref=reach.token))
    return nav.record(family=family,
                      refused={"token": reach.token, "kind": reach.kind,
                               "allowed": list(named_allowed)},
                      blocked=False, alternatives=alts, profile=profile)


def _deny_navigate(reach: Reach, rule: Rule, profile) -> dict:
    """A `may not reach` deny refusal: drop the reach (author), or narrow the
    deny rule (operator). The deny wins over any allow, so there is no re-route
    to an in-policy capability under it."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, additive
    drop_where = ("the emission" if reach.kind == "emission" else "the host-code")
    alts = [
        nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=(f"drop the reach: remove {drop_where} edge that reaches "
                    f"`{reach.token}` (the why-trace names it)"),
            ref=reach.token, clears=True),
        nav.alternative(
            enacts=nav.ENACTS_OPERATOR,
            action=(f"narrow the `may not reach [{', '.join(rule.patterns)}]` "
                    f"deny rule so `{reach.token}` is no longer matched "
                    f"(referenced, not applied)"),
            ref=reach.token),
    ]
    return nav.record(family="policy-deny",
                      refused={"token": reach.token, "kind": reach.kind,
                               "denied": list(rule.patterns)},
                      blocked=False, alternatives=alts, profile=profile)


def _only_violation(manifest: dict, name: str, reach: Reach,
                    rule: OnlyRule, profile=None) -> Violation:
    """A non-owner component reaching a capability of an owner-set rule (issue
    #3656). The message names the rule, the offending component and the
    capability; the why-trace is the reach chain, as for a deny refusal."""
    detail = (f"via emission `{reach.via}`" if reach.kind == "emission"
              else "through host code")
    message = (f"policy violation: only components matching "
               f"`{rule.selector}` may reach "
               f"[{', '.join(rule.patterns)}], but `{name}` reaches "
               f"`{reach.token}` {detail} — admission refused "
               f"(boundary policy, issue #3656)")
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=_reach_step(manifest, name, reach))
    nav = _only_navigate(reach, rule, profile)
    return Violation("only", name, reach.token, message, why, navigate=nav)


def _only_navigate(reach: Reach, rule: OnlyRule, profile) -> dict:
    """An owner-set refusal: drop the reach (author), or widen the owner set
    (operator). The capability is not denied outright — the owner may still
    reach it — so the operator edit names the owner glob, not a deny rule."""
    from . import navigate as nav  # noqa: PLC0415 — lazy, additive
    drop_where = ("the emission" if reach.kind == "emission" else "the host-code")
    alts = [
        nav.alternative(
            enacts=nav.ENACTS_AUTHOR,
            action=(f"drop the reach: remove {drop_where} edge that reaches "
                    f"`{reach.token}` (the why-trace names it)"),
            ref=reach.token, clears=True),
        nav.alternative(
            enacts=nav.ENACTS_OPERATOR,
            action=(f"widen the owner set: add this component to the "
                    f"`only component {rule.selector}` rule so it may reach "
                    f"`{reach.token}` (referenced, not applied)"),
            ref=reach.token),
    ]
    return nav.record(family="policy-only",
                      refused={"token": reach.token, "kind": reach.kind,
                               "owners": rule.selector,
                               "capabilities": list(rule.patterns)},
                      blocked=False, alternatives=alts, profile=profile)


def _declassify_violation(manifest: dict, name: str, origin: str,
                          rule: Rule) -> Violation:
    """A component declassifies an origin a `may not declassify` rule forbids
    (item 249, Slice C)."""
    where = (f"realm `{rule.selector}`" if rule.scope == "realm"
             else f"components matching `{rule.selector}`")
    file, _ = _location(manifest, name)
    message = (f"policy violation: {where} may not declassify "
               f"[{', '.join(rule.patterns)}], but `{name}` declassifies "
               f"`{origin}` taint — the downgrade is forbidden; admission "
               f"refused (boundary policy, item 249 Slice C)")
    steps = [
        TraceStep(name, "component", file, None,
                  f"declassifies `{origin}` taint (an `endorse[{origin}]`)"),
        TraceStep(origin, "declassify", None, None, "forbidden downgrade",
                  (origin,)),
    ]
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=steps)
    return Violation("declassify", name, origin, message, why)


def _taint_flow_violation(manifest: dict, name: str, rule: TaintFlowRule,
                          reach: Reach) -> Violation:
    """A component routes `origin` taint into a capability a taint-flow rule
    forbids (item 249, Slice D). The exfiltration edge, named with its chain."""
    file, _ = _location(manifest, name)
    approval = (" without approval" if rule.without_approval else "")
    hint_tail = (" (acquire an approval and thread it on the send: `emit … with a`)"
                 if rule.without_approval else "")
    message = (f"policy violation: `{rule.origin}`-taint may not reach "
               f"[{', '.join(rule.patterns)}]{approval}, but `{name}` carries "
               f"`{rule.origin}`-origin data to `{reach.token}` — the flow is "
               f"forbidden; admission refused (boundary policy, item 249 Slice "
               f"D){hint_tail}")
    steps = [
        TraceStep(name, "component", file, None,
                  f"carries `{rule.origin}`-origin taint to an emission"),
        TraceStep(reach.token, reach.kind, None, None, "forbidden taint flow",
                  (reach.token,)),
    ]
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN, steps=steps)
    return Violation("taint-flow", name, reach.token, message, why)


def _evidence_subject_phrase(report: "RuleReport") -> str:
    if report.scope == "mcp":
        return "MCP-admitted components"
    if report.scope == "realm":
        return f"realm `{report.selector}`"
    if report.scope == "capability":
        return f"components reaching `{report.selector}`"
    if report.origin == "registry":
        return f"registry-resolved components matching `{report.selector}`"
    return f"components matching `{report.selector}`"


# item 274, design §2.6: the closed facet registry, one producer per facet. The
# refusal names the producer that RECORDS the missing fact; it never predicts the
# outcome (a re-run may still fail). Off-table facets fall back to a generic
# producer phrase (`--recompute` for a stale-standing fact).
_EVIDENCE_PRODUCER = {
    "fault-sweep": "the fault gauntlet run that records the sweep dossier",
    "attestation": "the attestation registration for this component",
    "publisher": "publishing this component under a trusted publisher",
    "register": "the registration that records the fact",
}


def _evidence_producer(facet: str) -> str:
    return _EVIDENCE_PRODUCER.get(
        facet, f"the `{facet}` producer (or `--recompute` when stale-standing)")


def _evidence_violation(manifest: dict, name: str, report: "RuleReport",
                        clause: "ClauseVerdict", profile=None) -> Violation:
    """A component fails an evidence threshold a rule requires (item 290). The
    why-trace is a CHAIN: component -> the failing facet with its recorded fact
    -> the rule's threshold (§3.4)."""
    file, _ = _location(manifest, name)
    where = _evidence_subject_phrase(report)
    tail = (f" ({clause.detail})" if clause.detail else "")
    message = (f"policy violation: {where} require evidence "
               f"[{clause.facet} {clause.threshold}], but `{name}` "
               f"{clause.facet} is `{clause.fact}` — admission refused "
               f"(confidence/evidence admission, item 290){tail}")
    steps = [
        TraceStep(name, "component", file, None,
                  f"{clause.facet}: recorded `{clause.fact}` "
                  f"({clause.standing})"),
        TraceStep(f"{clause.facet} {clause.threshold}", "evidence", None, None,
                  "required threshold", (clause.facet,)),
    ]
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=steps)
    from . import navigate as nav  # noqa: PLC0415 — lazy, additive
    nav_rec = nav.evidence_navigate(
        facet=clause.facet, threshold=clause.threshold, fact=clause.fact,
        producer=_evidence_producer(clause.facet), rule_line=_rule_line(report),
        profile=profile)
    return Violation("evidence", name, clause.facet, message, why,
                     navigate=nav_rec)


def _approval_edge_covers(edge_scope: str, token: str) -> bool:
    """Whether an endorse's threaded `Approval[edge_scope]` covers a required
    `declassify.<origin>` token — the same glob/equality rule the emit approval
    coverage uses."""
    return fnmatchcase(token, edge_scope) or edge_scope == token


def _declassify_approval_violation(manifest: dict, name: str, origin: str,
                                   token: str) -> Violation:
    file, _ = _location(manifest, name)
    message = (f"policy violation: capability `{token}` requires approval, but "
               f"component `{name}` endorses `{origin}` taint with no covering "
               f"`with` approval edge — admission refused (item 249 Slice C, on "
               f"the item 246 surface). Acquire an approval (`let a = await "
               f"approval[{token}] {{ ... }}`) and thread it "
               f"(`endorse[{origin}](v, reason = \"...\") with a`)")
    steps = [
        TraceStep(name, "component", file, None,
                  f"endorses `{origin}` taint without approval"),
        TraceStep(token, "declassify", None, None, "approval-required downgrade",
                  (token,)),
    ]
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=steps)
    return Violation("declassify-approval", name, token, message, why)


def _tenant_violations(audit: dict, manifest: dict) -> list[Violation]:
    """`tenants never reach each other`: two components in *different* realms
    that reach a common named boundary. Their isolation is not real — one
    tenant's world touches a boundary the other's does too.

    A pure set operation: partition the reach of each realm-bearing component,
    then any named token in two disjoint realms' reach is a cross-tenant leak.
    `*` is excluded — an unnameable reach is caught by the allow-lists, and it
    would pair every tenant with every other for no actionable reason.
    """
    tenants: list[tuple[str, frozenset[str], set[str]]] = []
    for name in _components(audit):
        realms = component_realms(manifest, name)
        if not realms:
            continue  # shared-realm component is not a tenant
        tokens = {r.token for r in component_reach(audit, name)
                  if r.token != UNBOUNDED}
        tenants.append((name, realms, tokens))

    seen: set[tuple[str, str, str]] = set()
    out: list[Violation] = []
    for i in range(len(tenants)):
        a_name, a_realms, a_tokens = tenants[i]
        for j in range(i + 1, len(tenants)):
            b_name, b_realms, b_tokens = tenants[j]
            if a_realms & b_realms:
                continue  # co-tenant (share a realm) — not a cross-tenant pair
            shared = a_tokens & b_tokens
            for token in sorted(shared):
                key = tuple(sorted((a_name, b_name))) + (token,)
                if key in seen:
                    continue
                seen.add(key)
                out.append(_tenant_violation(manifest, a_name, a_realms,
                                             b_name, b_realms, token))
    return out


def _tenant_violation(manifest: dict, a: str, a_realms: frozenset[str],
                      b: str, b_realms: frozenset[str], token: str) -> Violation:
    a_r = ", ".join(sorted(a_realms))
    b_r = ", ".join(sorted(b_realms))
    message = (f"policy violation: tenants never reach each other, but `{a}` "
               f"(realm {a_r}) and `{b}` (realm {b_r}) both reach `{token}` "
               f"— their isolation is not real; admission refused "
               f"(boundary policy, item 33)")
    fa, _ = _location(manifest, a)
    fb, _ = _location(manifest, b)
    steps = [
        TraceStep(a, "component", fa, None, f"realm {a_r}, reaches `{token}`"),
        TraceStep(token, "boundary", None, None, "shared across tenants",
                  (token,)),
        TraceStep(b, "component", fb, None, f"realm {b_r}, reaches `{token}`"),
    ]
    why = WhyTrace(kind="cross-tenant-reach", subject=token, shape=SET,
                   steps=steps)
    return Violation("tenant", a, token, message, why)


# ------------------------------------------------- item 246: approval admission

def _component_approval_edges(comp: dict) -> set:
    """The set of `Approval[C']` scopes a component threads — the `with e`
    capability recorded on each of its `emit` steps by lowering. A crossing to a
    required capability is covered iff one of these scopes covers it."""
    scopes: set = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            if node.get("step") == "emit" and isinstance(node.get("approval"), dict):
                cap = node["approval"].get("capability")
                if cap:
                    scopes.add(cap)
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for value in node:
                walk(value)

    walk(comp.get("body") or [])
    return scopes


def approval_admission(policy: Policy, ir: dict, profile=None) -> list[Violation]:
    """Refuse admission for a component that reaches a POLICY-approval-required
    capability with no covering `with` edge (item 246, Slice 2, Decision 3 rule
    2). Evaluated at admission over the audit graph, the same place the sandbox
    refuses, before any runtime is touched. Operator-owned: the requirement lives
    in the policy, so an author cannot waive it by omission.

    v1 is component-scoped (the design's sound coarser fallback): a component
    reaching required `C` with NO covering edge anywhere is refused; the runtime
    frame check is the per-crossing defense-in-depth. An unnameable `*` reach is
    NOT subject to this rule — a `*` crossing can never be approved into and
    receives only the per-call ticket (Decision 1, the `*` row)."""
    if not policy.approval_rules:
        return []
    from .audit_diff import audit_report  # noqa: PLC0415 — lazy, no cordis
    audit = audit_report(ir)
    manifest = audit.get("manifest") or {}
    violations: list[Violation] = []
    by_name = {c["name"]: c for c in ir.get("components") or []}
    for name in _components(audit):
        comp = by_name.get(name)
        if comp is None:
            continue
        edges = _component_approval_edges(comp)
        for reach in component_reach(audit, name):
            token = reach.token
            if token == UNBOUNDED:
                continue
            rule = policy.approval_rule_for(token)
            if rule is None:
                continue
            if any(fnmatchcase(token, scope) or scope == token for scope in edges):
                continue
            violations.append(
                _approval_violation(manifest, name, reach, rule, profile))
    return violations


def _approval_violation(manifest: dict, name: str, reach: Reach,
                        rule: ApprovalRule, profile=None) -> Violation:
    detail = (f"via emission `{reach.via}`" if reach.kind == "emission"
              else "through host code")
    message = (f"policy violation: capability `{reach.token}` requires approval, "
               f"but component `{name}` reaches it {detail} with no `with` "
               f"approval edge — admission refused (item 246, unreachable-"
               f"without). Acquire an approval (`let a = await approval"
               f"[{reach.token}] {{ ... }}`) and thread it (`emit … with a`)")
    why = WhyTrace(kind="policy-authority", subject=name, shape=CHAIN,
                   steps=_reach_step(manifest, name, reach))
    from . import navigate as nav  # noqa: PLC0415 — lazy, additive
    # the grant ledger is a RUNTIME surface (mcp/session), not held here at
    # admission; a covering standing grant, when a caller threads one, is always
    # a `candidate`/`live` alternative (TOCTOU, the HIGH fix), never a promise.
    nav_rec = nav.approval_navigate(
        token=reach.token, ttl_ms=rule.ttl_ms if rule is not None else None,
        profile=profile)
    return Violation("approval", name, reach.token, message, why,
                     navigate=nav_rec)


# ------------------------------------------------------------- enforcement

def first_error(violations: list[Violation]) -> RevlError | None:
    """The first violation as a raisable `RevlError` (admission is all-or-
    nothing) — with the why-trace attached, like every other §5 refusal."""
    if not violations:
        return None
    v = violations[0]
    file = v.why.steps[0].file if v.why.steps else None
    hint = ("state what a component may reach in the policy file; a boundary "
            "outside its allow-list, a denied one, or a cross-tenant reach "
            "refuses admission (boundary policy, docs/boundary-policy.md)")
    # item 274: thread the violation's navigable-refusal map onto the raised
    # error so `classify()`/`--json` carry it (additive; None for a violation
    # that built none, so every existing surface is byte-identical).
    return RevlError(file, None, v.message, hint=hint, why=v.why,
                     navigate=v.navigate)


def enforce(policy: Policy, audit: dict,
            mcp_components: frozenset[str] | set[str] | None = None,
            *, profile=None) -> None:
    """Evaluate and raise on the first violation. Admission calls this; a
    clean policy returns silently. `profile` (item 274) is the untrusted-author
    admission profile, threaded so the navigable-refusal map is redacted to the
    collapsed verdict for an untrusted author."""
    error = first_error(evaluate(policy, audit, mcp_components, profile=profile))
    if error is not None:
        raise error


def _rule_line(report: "RuleReport") -> str:
    facets = ", ".join(f"{c.facet} {c.threshold}" for c in report.clauses) \
        if report.clauses else ""
    prefix = {"mcp": "mcp", "realm": f"realm {report.selector}",
              "capability": f"capability {report.selector}"}.get(
                  report.scope,
                  (f"component registry:{report.selector}"
                   if report.origin == "registry"
                   else f"component {report.selector}"))
    tail = f" [{facets}]" if facets else ""
    sa = " self-attested" if report.self_attested else ""
    # issue #2753: a soft rule reads as written (`review on evidence [...]`),
    # so the report names the operator's declared disposition, not a refusal.
    kind = (f"{report.outcome} on evidence" if report.outcome
            else "requires evidence")
    return f"{prefix} {kind}{tail}{sa}"


def _decided_clause(report: "RuleReport", clause: "ClauseVerdict", *,
                    register: bool = False) -> dict:
    """The clause that decided one component's graded outcome (issue #2753).

    `register` selects the `requires register` rule line, because a register
    report is a hard member of the same admission family but is not an
    evidence-facet rule (`_rule_line` would spell it as `requires evidence`)."""
    rule = (f"capability {report.selector} requires register {clause.threshold}"
            if register else _rule_line(report))
    return {"rule": rule, "facet": clause.facet,
            "threshold": clause.threshold, "fact": clause.fact,
            "standing": clause.standing}


def _graded_outcome(policy: Policy, entry: dict) -> dict:
    """Grade one component's evidence and register clauses into ONE advisory
    outcome (issue #2753).

    The hard predicate decides first and can never grade `admit`: a failing
    hard clause maps to `quarantine` when the policy declares `quarantine
    required` (the operator's containment path) and to the gate's own `refuse`
    otherwise. `requires register` floors are hard members of the same
    admission family, so a failing floor decides here too; leaving them
    ungraded would report `admit` for a component the gate refuses on a
    register violation. With no hard failure, the STRICTEST failing soft
    outcome wins (`review` over `canary` over `observe`), so a lenient soft
    rule can never hide a stricter one. If nothing fails, the outcome is
    `admit`.

    The result names the clause that decided it; `decidedBy` is None only for
    `admit`, where no clause decided anything.

    This function grades the evidence and register reports only. The caller
    MUST override a non-hard result to `refuse` when the component is refused
    by another rule family (reach, approval, tenant, idempotent-teardown):
    otherwise the report would pair `refused: true` with `admit`, turning a
    refusal into an admission for anything reading `outcome.name`.
    """
    hard = None
    soft = None
    for report in entry["evidence"]:
        if not report.selected:
            continue
        if report.outcome is None:
            for clause in report.failed():
                if hard is None:
                    hard = (report, clause, False)
                break
        else:
            for clause in report.soft_failed():
                if (soft is None or
                        _OUTCOME_RANK[report.outcome]
                        > _OUTCOME_RANK[soft[0].outcome]):
                    soft = (report, clause)
                break
    if hard is None:
        for report in entry["registers"]:
            if not report.selected:
                continue
            for clause in report.failed():
                hard = (report, clause, True)
                break
            if hard is not None:
                break
    if hard is not None:
        report, clause, register = hard
        return {"name": "quarantine" if policy.quarantine_required else "refuse",
                "hard": True,
                "decidedBy": _decided_clause(report, clause,
                                             register=register)}
    if soft is not None:
        report, clause = soft
        return {"name": report.outcome, "hard": False,
                "decidedBy": _decided_clause(report, clause)}
    return {"name": "admit", "hard": False, "decidedBy": None}


def _outcome_text(outcome: dict, component: str | None = None) -> str:
    """Render one graded outcome for the human `policy evaluate` report."""
    name = outcome["name"]
    decided = outcome.get("decidedBy")
    if not decided:
        return f"graded outcome: {name} (every selected hard clause holds)"
    if "kind" in decided:
        # A refusal from another rule family overrides the evidence grade; its
        # `decidedBy` names the violation (kind and token) and its subject,
        # which may be a recovery entry rather than the owning component.
        subject = decided.get("component")
        where = f"subject `{subject}`, " if subject else ""
        return (f"graded outcome: {name} ({where}{decided['kind']} violation "
                f"on `{decided.get('token') or '-'}`)")
    who = f"component {component}, " if component else ""
    return (f"graded outcome: {name} ({who}{decided['facet']} "
            f"{decided['threshold']} is {decided['fact']}; decided by "
            f"`{decided['rule']}`)")


def explain(policy: Policy, audit: dict,
            mcp_components: frozenset[str] | set[str] | None = None,
            *, evidence: dict | None = None, origins: dict | None = None,
            trusted_publishers=frozenset(), key=None,
            evidence_ir: dict | None = None,
            recompute: bool = False, recompute_ir: dict | None = None,
            recompute_gauntlet: dict | None = None,
            recompute_producer=None,
            component: str | None = None) -> dict:
    """The `revl policy evaluate` dry-run: run the SAME `evaluate` (the gate's
    refusal set is authoritative), plus the per-clause reports for the explain
    body. Returns a JSON-able dict; `render_explain` prints it. Nothing is
    admitted, refused, or mutated (§7).

    A policy with evidence or register rules also gets a graded `outcome`
    section (issue #2753), per component and overall: `admit`, a soft
    `observe`/`canary`/`review`, or the hard `quarantine`/`refuse`. The outcome
    is ADVISORY and is derived from the same clause verdicts; it never adds a
    violation, and the gate's `refused` flag remains authoritative.

    With `recompute` (slice 3, §4), the same recompute inputs feed BOTH the
    authoritative `evaluate` and the report, so the recomputed facts the report
    shows are exactly the facts the verdict was reached on (one comparison
    site)."""
    mcp_components = frozenset(mcp_components or ())
    violations = evaluate(
        policy, audit, mcp_components, evidence=evidence, origins=origins,
        trusted_publishers=trusted_publishers, key=key, evidence_ir=evidence_ir,
        recompute=recompute, recompute_ir=recompute_ir,
        recompute_gauntlet=recompute_gauntlet,
        recompute_producer=recompute_producer)
    reports = _rule_reports(
        policy, audit, mcp_components, evidence=evidence, origins=origins,
        trusted_publishers=trusted_publishers, key=key,
        evidence_ir=evidence_ir, recompute=recompute,
        recompute_ir=recompute_ir,
        recompute_gauntlet=recompute_gauntlet,
        recompute_producer=recompute_producer) if (
            policy.evidence_rules or policy.register_rules) else {}
    refused = {v.component for v in violations}
    violations_by_component: dict[str, list] = {}
    for violation in violations:
        violations_by_component.setdefault(violation.component, []).append(violation)
    inert = _inert_evidence_selectors(policy, reports) if reports else []
    has_graded_rules = bool(policy.evidence_rules or policy.register_rules)
    comps = []
    all_comps = []
    for name in _components(audit):
        entry = reports.get(name, {"evidence": [], "registers": []})
        rule_objs = []
        n_selected_clauses = 0
        n_selecting = 0
        n_hard_clauses = 0
        n_soft_failed = 0
        for r in entry["evidence"]:
            clause_objs = [
                {"facet": c.facet, "threshold": c.threshold, "fact": c.fact,
                 "pass": c.passed, "standing": c.standing,
                 **({"detail": c.detail} if c.detail else {})}
                for c in r.clauses]
            if r.selected:
                n_selecting += 1
                n_selected_clauses += len(r.clauses)
                if r.outcome is None:
                    n_hard_clauses += len(r.clauses)
                else:
                    n_soft_failed += len(r.soft_failed())
            rule_obj = {"rule": _rule_line(r), "selected": r.selected,
                        "selfAttested": r.self_attested,
                        "clauses": clause_objs}
            if r.outcome is not None:
                rule_obj["outcome"] = r.outcome
            rule_objs.append(rule_obj)
        for r in entry["registers"]:
            rule_objs.append(
                {"rule": f"capability {r.selector} requires register "
                         f"{r.clauses[0].threshold if r.clauses else '?'}",
                 "selected": r.selected, "clauses": []})
            if r.selected:
                n_selecting += 1
        refused_here = name in refused
        if refused_here:
            verdict = "would be REFUSED"
        elif n_selecting == 0:
            verdict = "admitted: no evidence rule selects this component"
        elif n_soft_failed:
            if n_hard_clauses:
                verdict = (f"admitted: {n_hard_clauses} hard clause(s) hold; "
                           f"{n_soft_failed} soft clause(s) fail")
            else:
                verdict = (f"admitted: no hard clause fails; "
                           f"{n_soft_failed} soft clause(s) fail")
        else:
            verdict = (f"admitted: all {n_selected_clauses} clause(s) across "
                       f"{n_selecting} selecting rule(s) hold")
        comp_obj = {"component": name, "origin": _component_origin(
            audit, origins, name), "selected": n_selecting > 0,
            "rules": rule_objs, "refused": refused_here, "verdict": verdict}
        if has_graded_rules:
            graded = _graded_outcome(policy, entry)
            if refused_here and not graded["hard"]:
                # A refusal from another rule family (reach, approval, tenant,
                # idempotent-teardown) is a hard refusal too. Never report
                # `admit` next to `refused: true`: that would turn a refusal
                # into an admission for anything reading `outcome.name`.
                violation = violations_by_component[name][0]
                graded = {
                    "name": "refuse", "hard": True,
                    "decidedBy": {"kind": violation.kind,
                                  "token": violation.token,
                                  "message": violation.message},
                }
            comp_obj["outcome"] = graded
        all_comps.append(comp_obj)
        if component and name != component:
            continue
        comps.append(comp_obj)
    outcome = None
    if has_graded_rules:
        # The overall outcome is the WHOLE composition's worst, not the
        # `--component`-filtered report's, so `--component Clean` cannot report
        # admit while another component fails a hard clause (issue #2753).
        best = None
        for comp_obj in all_comps:
            candidate = comp_obj["outcome"]
            if (best is None or _OUTCOME_RANK[candidate["name"]]
                    > _OUTCOME_RANK[best[1]["name"]]):
                best = (comp_obj["component"], candidate)
        if best is None:
            outcome = {"name": "admit", "hard": False, "decidedBy": None}
        else:
            name, candidate = best
            decided = candidate["decidedBy"]
            outcome = {"name": candidate["name"], "hard": candidate["hard"],
                       "decidedBy": ({**decided, "component": name}
                                     if decided else None)}
        if violations and not outcome["hard"]:
            # A violation that is not attributed to a reportable component (the
            # document-global `requires idempotent-teardown` floor names the
            # recovery entry) must still make the overall outcome hard. The
            # layer may never report `admit` while `refused` is true.
            violation = violations[0]
            outcome = {
                "name": "refuse", "hard": True,
                "decidedBy": {"kind": violation.kind,
                              "token": violation.token,
                              "message": violation.message,
                              "component": violation.component},
            }
    result = {
        "policy": policy.source,
        "recomputed": bool(recompute),
        "components": comps,
        "inertSelectors": [
            {"kind": kind,
             "rule": (_rule_line(RuleReport(
                 r.scope, r.selector, r.origin, r.self_attested, False, (),
                 r.outcome))
                 if kind == "evidence"
                 else f"capability {r.capability} requires register {r.at_least}")}
            for kind, r in inert],
        "refused": bool(violations),
        "violations": [{"kind": v.kind, "component": v.component,
                        "token": v.token, "message": v.message} for v in violations],
    }
    if outcome is not None:
        result["outcome"] = outcome
    return result


def render_explain(result: dict) -> str:
    """Human-readable `revl policy evaluate` report (§7)."""
    lines: list[str] = []
    where = f" ({result['policy']})" if result.get("policy") else ""
    recomputed = (", evidence recomputed locally" if result.get("recomputed")
                  else "")
    lines.append(f"policy evaluate{where}: dry-run, nothing admitted or "
                 f"refused{recomputed}")
    lines.append("")
    for comp in result["components"]:
        origin = f" [origin: {comp['origin']}]" if comp.get("origin") else ""
        lines.append(f"component {comp['component']}{origin}")
        selecting = [r for r in comp["rules"] if r["selected"]]
        if not selecting:
            lines.append("  (no evidence rule selects this component)")
        for r in comp["rules"]:
            if not r["selected"]:
                continue
            sa = "  [self-attested]" if r.get("selfAttested") else ""
            lines.append(f"  rule: {r['rule']}{sa}")
            for c in r["clauses"]:
                glyph = "PASS" if c["pass"] else "FAIL"
                detail = f"   {c['detail']}" if c.get("detail") else ""
                # a fact wider than its column (the `strength` sentence, issue
                # #2804) keeps a gap before `required`, not a glued word
                gap = "  " if len(c["fact"]) >= 24 else ""
                lines.append(
                    f"    {c['facet']:<18}{c['fact']:<24}{gap}"
                    f"required {c['threshold']:<10}({c['standing']}) "
                    f"{glyph}{detail}")
        if comp.get("outcome"):
            lines.append("  " + _outcome_text(comp["outcome"]))
        lines.append(f"  verdict: {comp['verdict']}")
        lines.append("")
    for inert in result["inertSelectors"]:
        demand = ("grades nothing" if " on evidence" in inert["rule"]
                  else "requires nothing")
        lines.append(f"inert selector ({inert['kind']}): `{inert['rule']}` "
                     f"selects no component in this composition; it {demand} "
                     f"(item 290, §7; item 249 inert-taint precedent)")
    if result["inertSelectors"]:
        lines.append("")
    if result.get("outcome"):
        decided = result["outcome"].get("decidedBy") or {}
        lines.append(_outcome_text(result["outcome"], decided.get("component")))
        lines.append("")
    verdict = ("REFUSED — at least one component would be refused"
               if result["refused"]
               else "clean — every selected component clears its thresholds")
    lines.append(f"gate verdict: {verdict}")
    return "\n".join(lines).rstrip()


def render_report(policy: Policy, violations: list[Violation]) -> str:
    """Human-readable gate report for the CLI."""
    if not violations:
        where = f" ({policy.source})" if policy.source else ""
        return (f"boundary policy{where}: clean — every component's reach is "
                f"within its declared authority.")
    lines = [f"boundary policy: {len(violations)} violation(s) — admission "
             f"REFUSED:", ""]
    for v in violations:
        lines.append(v.render())
        lines.append("")
    return "\n".join(lines).rstrip()

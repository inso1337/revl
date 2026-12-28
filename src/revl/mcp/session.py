"""A live composition an agent can drive in memory.

`revl run` boots a composition and holds it for a human at a REPL. This is
the same thing for a machine: no files, no stdout trace (which would corrupt
the JSON-RPC stream), and every step reported as data.

The point is the loop it enables. An agent can *generate → check → admit →
load → call → assert-no-residue → fix* without a candidate component ever
existing on disk: a rejected or misbehaving draft leaves nothing behind to
clean up, and only code that has already proven itself gets written out.

Implementation note: `run._Driver` already knows how to emit, load and tear
down a composition, so this subclasses it and redirects the trace instead of
duplicating the lifecycle. The event loop is owned here and advanced per
call — between tool calls the composition is simply idle.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import contextvars
import copy
import dataclasses
import functools
import hashlib
import io
import marshal
import os
import pickle
import re
import sys
import threading
import types
import weakref
from fnmatch import fnmatchcase

from .. import cap_order
from .. import intent as _intent
from .._paths import backends_root, python_backend_emitter, venv_python
from ..gate import _ir_referenced_names
from ..holes import collect as collect_holes
from ..holes import summarize as summarize_holes
from ..plain import plain as _plain_sentence
from ..refusal import refusals
from ..taint import REDACTED_SECRET
from ..typecheck import compatible
from ..unit_cache import compiler_digest, has_sources
from . import arg_check as _arg_check
from . import operator as _operator
from . import quorum as _quorum
from . import identity as _identity
from .inline_loop import InlineLoop
from .approval import ApprovalRequired
from .undo_record import undo_cold_start_note, undo_dropped_state_note
from .approval import UnencodableTicketArgs
from .approval import _args_digest


# Issue #3380: one Session runs at a time per process. The Python runtime kept
# the running session's owner (`runtime._SESSION_OWNER`), its host trace and
# other module slots once for the whole process, so a verb of one session on one
# thread and a verb of another on a second thread interleaved with the wrong
# owner in the slot. The owner, the trace and the stack of activating frames
# are context-local now (slice 2); the live-instance registry, the clock and
# the frame table are still one per process, so every verb that sets the
# owner, and every drive of a session's loop, takes this turn. Another thread
# waits for it, up to
# `_TURN_TIMEOUT` seconds, then gets a SessionError naming the holder. On the
# thread that holds it, only the same session's own nested steps pass; any other
# entry (a second session, or this session re-entered from inside its running
# loop) is refused at once, because waiting there would never end. `estop`
# takes no turn: it must reach a session whose call is stuck.
_TURN_LOCK = threading.Lock()
_TURN_TIMEOUT = 30.0
_TURN_HOLDER: dict = {"session": None, "thread": None, "label": "",
                      "lend": None, "lender": None, "borrowed": False,
                      "orphaned": False}
_TURN_BORROW = threading.Lock()   # guards a lend and its borrow
_TURN_LENT: contextvars.ContextVar = contextvars.ContextVar(
    "revl_session_turn_lent", default=None)


def _turn_label(session) -> str:
    return (f"session {id(session):#x} on thread "
            f"{threading.current_thread().name!r}")


def _busy(session, why: str) -> SessionError:
    return SessionError(
        f"{_turn_label(session)} cannot run: {why}. One session runs at a "
        "time per process (issue #3380), and waiting here would never end",
        code="SESSION_BUSY")


def _close_unawaited(coro) -> None:
    """Close a coroutine a refusal kept from running, so it never warns."""
    close = getattr(coro, "close", None)
    if close is not None:
        close()


class _SessionTurn:
    """The process's session turn for one session (issue #3380)."""

    __slots__ = ("session", "nested", "lent")

    def __init__(self, session) -> None:
        self.session = session
        self.nested = False
        self.lent = None

    def __enter__(self):
        held = _TURN_HOLDER
        me = threading.get_ident()
        if (getattr(self.session, "_concurrent_serve", False)
                and self.session._owner_thread is not None):
            # issue #3813: the served session's loop idles on its owner thread
            # (#3444) and asyncio runs any number of tasks on one loop, so
            # several request threads may drive this one session at once; the
            # turn stays exclusive for every other session (#3380). A drive
            # from the owner thread itself never reaches here: `_run` refuses
            # it as re-entry before taking the turn.
            self.nested = True
            return self
        if held["thread"] == me:
            # nested unless this thread is the one running the session's
            # loop (inside a body or a loop callback): issue #3444 keys this
            # on the running loop, not on `loop.is_running()`, which is true
            # on every thread while the owner thread idles the loop
            loop = self.session._loop
            if held["session"] is self.session and not (
                    loop is not None and asyncio._get_running_loop() is loop):
                self.nested = True
                return self
            raise _busy(self.session, f"{held['label']} holds the process's "
                        "session turn on this same thread")
        token = _TURN_LENT.get()
        with _TURN_BORROW:
            if held["lender"] == me:
                raise _busy(self.session, "this thread lent its session turn "
                            f"to {held['label']}, which it is joining")
            if token is not None and token is held["lend"]:
                if held["borrowed"]:
                    raise _busy(self.session, "the lent session turn is "
                                f"already borrowed by {held['label']}")
                # the holder lent its turn to this thread (`_lend_turn`)
                self.lent = (held["session"], held["thread"], held["label"])
                held.update(session=self.session, thread=me,
                            label=_turn_label(self.session), borrowed=True)
                return self
        timeout = _TURN_TIMEOUT
        if not _TURN_LOCK.acquire(timeout=timeout):
            holder = held["label"] or "another session"
            raise SessionError(
                f"{_turn_label(self.session)} waited {timeout:g} s for the "
                f"process's session turn, held by {holder}. One session runs "
                "at a time per process (issue #3380)", code="SESSION_BUSY")
        held.update(session=self.session, thread=me,
                    label=_turn_label(self.session), lend=None, lender=None,
                    borrowed=False, orphaned=False)
        return self

    def __exit__(self, *exc) -> bool:
        if self.nested:
            return False
        held = _TURN_HOLDER
        with _TURN_BORROW:
            if self.lent is not None:
                if not held["orphaned"]:
                    session, thread, label = self.lent
                    held.update(session=session, thread=thread, label=label,
                                borrowed=False)
                    return False
                # the lender's turn ended while this borrow ran: the lock
                # passed to this borrower, which releases it now
            elif held["borrowed"]:
                # a borrower outlived the lend (`_lend_turn` raised for it):
                # hand it the lock rather than release it under its feet
                held["orphaned"] = True
                return False
            held.update(session=None, thread=None, label="", lend=None,
                        lender=None, borrowed=False, orphaned=False)
        _TURN_LOCK.release()
        return False


@contextlib.contextmanager
def _lend_turn():
    """Lend the session turn this thread holds to a worker it joins (#3380).

    For a host body that must boot a scratch Session from inside a running
    session's method (`truc ship` re-running the gauntlet): asyncio refuses a
    second loop on this thread, so the scratch runs on a worker thread, and the
    worker would wait for the turn this thread holds while this thread waits for
    the worker. Inside the block, a session step on a thread whose context was
    copied from this one (`contextvars.copy_context()` taken inside the block)
    runs under the lent turn, one borrower at a time; a second borrower, and
    this thread driving a session, are refused at once. Each lend has a token
    of its own, retired when the block ends, so a copy that outlives the block
    lends nothing. The runtime's session owner and host trace are context-local
    (slice 2 of #3380): the borrower sets its own in its copied context and
    the lender's are untouched; on exit they are set again all the same, so a
    host body that changed them in this context gets the lender's back. A
    borrower still running at exit is an error (join it inside the block). On
    that orphan path the lock passes to the borrower, the lender's thread is
    refused at once until the borrower's step ends, and the borrower's step
    keeps its own owner and trace. The lender recovers on its next call.
    Outside a held turn it lends nothing."""
    held = _TURN_HOLDER
    me = threading.get_ident()
    with _TURN_BORROW:
        # a holder lends; so does a borrower (a body on the owner loop, issue
        # #3444), whose own borrow is put back when the block ends; a thread
        # already lending lends nothing more
        lending = held["thread"] == me and (held["lend"] is None
                                            or held["borrowed"])
        if lending:
            borrow = ((held["lend"], held["lender"]) if held["borrowed"]
                      else None)
            token = object()
            held.update(lend=token, lender=me, borrowed=False)
    if not lending:
        yield
        return
    lender = held["session"]
    driver = lender._driver
    runtime = driver.runtime if driver is not None else None
    owner = runtime.session_owner() if runtime is not None else None
    reset = _TURN_LENT.set(token)
    try:
        yield
    finally:
        _TURN_LENT.reset(reset)
        with _TURN_BORROW:
            outlived = held["borrowed"] or held["thread"] != me
            if borrow is not None and not outlived:
                # the lender was itself a borrower: its borrow is back
                held.update(lend=borrow[0], lender=borrow[1], borrowed=True)
            else:
                # an orphan keeps `lender`, so this thread is refused at once
                held.update(lend=None, lender=me if outlived else None)
        if outlived:
            raise SessionError(
                f"{held['label']} still runs under the session turn "
                f"{_turn_label(lender)} lent it: a borrower must be joined "
                "inside the lend (issue #3380)", code="SESSION_BUSY")
        if runtime is not None:
            if owner is not None:
                runtime.set_session_owner(owner)
            else:
                runtime.clear_session_owner()
            lender._own_host_trace()


def _one_turn(method):
    """Hold the process's session turn for the whole of `method` (issue #3380):
    the methods that set or clear the runtime's session owner, and the verbs
    that change session state before their first drive, so a refusal leaves
    that state as it was."""
    @functools.wraps(method)
    def held(self, *args, **kwargs):
        with _SessionTurn(self):
            return method(self, *args, **kwargs)
    return held



def _trust_the_author(ir) -> list:
    """The effects whose `undo` revl cannot prove reverses them (issue #1945):
    every step the compiler stamped `inverse: asserted` (a service, extern or
    SQL reversal) or `inverse: declared` (an extern's declared inverse, whose
    host body is the declaration's word). They are listed beside the verdict,
    never counted against it: `noResidue` judges what the runtime can observe.

    Both bracket positions are walked (issue #1859): a provide method's body,
    and the component's ACTIVATION body, whose own effect brackets carry the
    same key. An activation-scope entry has no method, so its `method` is the
    `<activation>` placeholder rather than a `service.method` name."""
    out: list = []

    def walk(steps, component, method):
        for step in steps or []:
            if not isinstance(step, dict):
                continue
            if step.get("inverse") in ("asserted", "declared"):
                out.append({"component": component, "method": method,
                            "inverse": step["inverse"]})
            for arm in ("then", "else", "body"):
                walk(step.get(arm), component, method)

    for comp in (ir or {}).get("components") or []:
        walk(comp.get("body"), comp.get("name"), "<activation>")
        for step in comp.get("body") or []:
            if step.get("step") != "provide":
                continue
            for m in step.get("methods") or []:
                walk(m.get("body"), comp.get("name"),
                     f"{step.get('name')}.{m.get('name')}")
    return out


def _raiser_name(token: str) -> str:
    """How a refusal names a ticket's raiser (issue #3216)."""
    return f"operator `{token}`" if token else "this session"


def _raiser_list(tokens) -> str:
    return ", ".join(_raiser_name(t) for t in sorted(tokens))


def _drain_driver_residue(driver) -> list:
    """Take the driver's unreported compensation residue (`NotReversed`
    records of disposed frames, `_Driver._compensation_residue`) and empty
    it, so a long-lived session does not keep every record (issue #3381)."""
    held = getattr(driver, "_compensation_residue", None)
    if not held:
        return []
    taken = list(held)
    held.clear()
    return taken


class SessionError(RuntimeError):
    """The session cannot do what was asked (no runtime, nothing loaded…).

    An optional `code` carries a machine-readable classification (e.g.
    ``STATE_UNDISCLOSED``, item 334) for a caller that must branch on the
    refusal rather than parse its prose; it defaults to None so every existing
    single-string raise is unchanged.

    An optional `repair` carries the structured minimal edit the raising check
    already knows (issue #2845): `target` (what to change), `edit` (the one
    edit), and `reason` (the rule that refused). It rides the MCP refusal
    payload through `server._session_error`, and it is structured only, so a
    refusal's prose is unchanged.

    An optional `plain` carries the author-facing sentence of the compile
    refusal this error rewraps (issue #3432), so the rewrap does not drop it;
    it rides the diagnostic beside the message."""

    def __init__(self, *args: object, code: str | None = None,
                 repair: dict | None = None, plain: str | None = None) -> None:
        super().__init__(*args)
        self.code = code
        self.repair = repair
        self.plain = plain


def _unencodable_args(key: str, method: str, purpose: str,
                      exc: Exception) -> SessionError:
    """issue #3005: an argument with no canonical encoding refuses the call by
    name (a session error, a 4xx on a face), never a crash. `purpose` names what
    the digest was for, so a no-policy `cache pure` call is not told about an
    approval ticket."""
    return SessionError(f"`{key}.{method}` is refused: its {purpose} is keyed "
                        f"by an argument digest, and {exc}")


def _session_args_digest(args, key: str, method: str, purpose: str) -> str:
    try:
        return _args_digest(args)
    except UnencodableTicketArgs as exc:
        raise _unencodable_args(key, method, purpose, exc) from None


class NothingLoaded(SessionError):
    """A verb that acts on the running composition, called with nothing loaded.
    Typed so the MCP surface can answer it with the reload that works
    (`revl.mcp.remedy.load_next`, issue #1691) instead of parsing the prose."""


def _note_spend(spends: list | None, entry: dict, use: int, ticket: dict) -> None:
    """Remember one per-call spend so `Session.call` can write its
    `approval-emission` once the crossing returns (issue #1781)."""
    if spends is None:
        return
    capability = entry.get("capability") or ",".join(
        ticket.get("classCCapabilities") or ticket.get("capabilities") or [])
    spends.append({"requestId": entry["requestId"], "use": use,
                   "capability": capability,
                   "component": ticket.get("component")})


class ApprovalRefused(SessionError):
    """A class-(c) crossing whose pending ticket an operator answered NO
    (`revl_revoke` with the ticket `hash`, issue #1553). Raised once, on the
    re-issue that question was holding, and fired nothing. A `SessionError`, so
    every surface that already reports a session refusal reports this one; the
    HTTP face names it (`approvalRefused`) because an app caller has to tell
    "no" apart from "not yet"."""

    def __init__(self, ticket: dict, refusal: dict) -> None:
        by = refusal.get("by") or "an operator"
        why = refusal.get("reason") or ""
        super().__init__(
            f"`{ticket.get('key')}.{ticket.get('method')}` was refused: {by} "
            f"revoked its pending ticket {ticket.get('hash')}"
            + (f" ({why})" if why else "")
            + ". Nothing fired. Asking again opens a new question",
            code="APPROVAL_REFUSED")
        self.ticket = ticket
        self.refusal = dict(refusal)


@dataclasses.dataclass(frozen=True)
class VerdictReview:
    """The review half of the item 483 exact-state verdict protocol, returned by
    `Session.prepare_verdict`. Frozen: presenting a review never mutates the
    session.

    `token` binds the session generation and the exact outstanding witness
    identities/revisions (via `SessionOwner.verdict_review_token`); retain it and
    pass it to `confirm_verdict`. `summary` is the human-facing digest of what
    the verdict will act on; `snapshot` is the full `WitnessSnapshot` the token
    was derived from (item 485)."""

    verdict: str
    token: str
    summary: dict
    snapshot: object


def _cap_covers(wide: str, narrow: str) -> bool:
    """`covers(wide, narrow)` over the two stored capability spellings: does the
    `wide` cone contain `narrow` (narrow at or below wide in the one order)?

    The single point where the gate speaks the item-294 partial order (the
    representation mandate: one relation, one implementation in `cap_order`).
    Both arguments are canonical stored spellings (bare dotted tokens, or the
    `token(name=value,...)` form the parser and `cap_order` emit). Fails CLOSED
    and ADDITIVE: a spelling `cap_order` cannot parse (never produced by the
    frontend, but a hand-passed verb argument might be malformed) falls back to
    byte-identical string equality, exactly the pre-Slice-2 predicate, so a
    parameter-free gate is bit-for-bit unchanged and no malformed string is ever
    silently widened into a match."""
    if wide == narrow:
        return True                     # the fast path: identical stored spelling
    try:
        return cap_order.covers(cap_order.parse_stored_cap(wide),
                                cap_order.parse_stored_cap(narrow))
    except cap_order.CapError:
        return False                    # unparseable -> only exact-string matches


def _delegation_narrowed(capability: str) -> list:
    """The parameters a delegation's grant spelling narrowed, for the chain link.

    `fs.write(path="/tmp", size="1MB")` narrows on `path` and `size`; a bare
    `fs.write` narrows on nothing. Reads the STORED canonical spelling (the one
    relation, `cap_order.parse_stored_cap`), so the chain records exactly what the
    ledger's grant declares and cannot drift from it. An unparseable spelling
    yields an empty list rather than inventing a narrowing (fail closed on the
    record, never on the use: the coverage check already refused or admitted)."""
    try:
        cap = cap_order.parse_stored_cap(capability)
    except cap_order.CapError:
        return []
    return [name for name, _ in cap.params]


def _delegation_covers(granted: str, use: str) -> bool:
    """Does a delegation minted for `granted` authorize a use of `use`?

    `use` is what a delegated method call reaches, spelled as the crossing's
    semantic identity (`fs.write`); the parameter narrowing is the LEASE's own
    and is not re-stated by a method call whose path is an ordinary argument.
    So an IDENTICAL stored spelling and an equal TOKEN both authorize; a wider or
    different token does not. A narrower use (the caller spelling parameters too)
    still has to be covered by the ordinary partial order.

    Reading the token rather than only `covers` is deliberate: `covers` refuses a
    bare `fs.write` under a granted `fs.write(path="/tmp")` because a bare token
    TOPS the cone, and that is the right answer for a MINT (`_grant_covers`).
    It is the wrong answer for a delegated USE, which cannot widen a grant it
    never re-states: a use names the granted token, and the value narrowing (a
    `path=` bound) rides the lease's own declaration. That narrowing is
    declared-and-audited, not mounted, until item 411's enforcement lands, and
    this seam claims no more (design §8.3 item 1)."""
    if _cap_covers(granted, use):
        return True
    try:
        token = cap_order.parse_stored_cap(granted).token
    except cap_order.CapError:
        return False
    return use == token


# -- item 470 Slice 5: the class-(c) approval gate as an intent refinement ----
#
# `intent.refine` compares what was DECLARED against what is about to RUN. At
# this gate the declaration is the operator's standing grant and the action is
# the class-(c) crossing, which is the one pairing in the tree where a
# declaration is held ACROSS TIME and a crossing is compared against it at the
# moment it fires. `_cap_covers` alone cannot be that comparison: it reads one
# dimension (the resource cone) and reads a parameter bound only on the crossing
# as "free on the wider side, so it only narrows" (`cap_order.covers`, clause 2),
# which for a CEILING parameter is backwards — a bigger spend is not a narrowing.
#
# The refusal direction here is the kernel's throughout: a crossing that cannot
# be SHOWN to refine the grant is refused, and refused means the crossing prompts
# for a single-use approval exactly as an ungranted one does. The gate never
# admits on a comparison it could not make.

#: The verb both sides of the gate's refinement state.
#:
#: `refine`'s verb dimension compares the operation an action performs against
#: the set a declaration permits, and this gate has no verb vocabulary at all:
#: item 470 §1 records that the tree's only `verb` notion
#: (`mcp/operator.TOOL_VERB`) names OPERATOR MANAGEMENT actions (load / swap /
#: approve), not operations performed at a boundary. So both records state the
#: same single name and the dimension is the IDENTITY here: it refuses nothing
#: and admits nothing the other dimensions did not. Stage 3 of the design note
#: (the operator profile) is what gives this gate a verb worth stating; until
#: then a sentinel is honest and a guessed verb would be an inferred intent,
#: which item 470's scope note forbids.
_GATE_VERB = "cross"

#: Ceiling parameters ERASED from both sides of the gate's refinement.
#:
#: `calls` (and its `requests` alias, which `cap_order` resolves onto it) is
#: METERED at this gate already: `_mint_grant` translates `calls=N` into the
#: shipped `remainingUses` counter and `_consume_grant` spends it, so one
#: crossing is one use and the counter IS the comparison of that quantity.
#: Handing it to the ceiling dimension as well would compare one bound twice by
#: two different rules and let the weaker comparison win — the exact hazard
#: `Intent.__post_init__` refuses a ceiling parameter on an object for. Every
#: other ceiling (`size`, `time`) is metered by NOTHING, which is why it has to
#: survive as a declaration for the refinement to read.
_METERED_CEILINGS = frozenset({"calls"})


def _gate_ceilings(bounds: dict) -> tuple:
    """The ceiling pairs this gate's refinement compares: the stated bounds
    minus the ones `remainingUses` already meters (`_METERED_CEILINGS`)."""
    return _intent.ceiling_params(
        {name: value for name, value in bounds.items()
         if name not in _METERED_CEILINGS})


def _gate_intent(capability: str, declared_ceilings: dict | None):
    """The `Intent` a declaration spelling states at this gate, or None when the
    spelling does not parse (the caller then falls back to string equality, the
    same additive fallback `_cap_covers` keeps).

    `declared_ceilings` is what the operator STATED and the mint erased out of
    the stored valuation (`grant["declaredCeilings"]`); a spelling that still
    carries its own ceilings (a revoke spelling, which is never erased)
    contributes them too. Tenancy is unstated (`None`) because this gate holds no
    realm to compare, and `None` on an intent is the non-constraining side of the
    kernel's tenant asymmetry, so it refuses nothing."""
    try:
        cap = cap_order.parse_cap(capability)
    except cap_order.CapError:
        return None
    obj, own = cap_order.split_ceilings(cap)
    bounds = dict(own)
    bounds.update(declared_ceilings or {})
    return _intent.Intent(obj, frozenset({_GATE_VERB}),
                          _gate_ceilings(bounds), None)


def _gate_action(capability: str, amounts: dict | None = None):
    """The `Action` a crossing spelling presents at this gate, or None when the
    spelling does not parse. The object valuation and the spend come off ONE
    spelling through `cap_order.split_ceilings`, the same split `Intent.from_cap`
    and `Action.from_cap` route through, so the declaration and the crossing
    cannot drift apart by being read twice."""
    try:
        cap = cap_order.parse_cap(capability)
    except cap_order.CapError:
        return None
    obj, own = cap_order.split_ceilings(cap)
    bounds = dict(own) if amounts is None else dict(amounts)
    return _intent.Action(obj, _GATE_VERB, _gate_ceilings(bounds), None)


def _collect_lease_requests(ir: dict) -> list:
    """Every `effect lease` acquisition in a composition's activation bodies
    (item 294 Slice 2). A lease step is a `let-effect` step carrying a `lease`
    marker (`{capability, ttlMs, uses}`); the lowering is the only producer.
    Returns `[{component, capability, ttlMs, uses}]` for the gate to raise a
    ticket per un-satisfied lease. A composition with no lease step yields the
    empty list, so the gate is inert (byte-identity)."""
    out: list = []

    def _walk(steps, component):
        for step in steps or []:
            if not isinstance(step, dict):
                continue
            lease = step.get("lease")
            if lease is not None:
                out.append({"component": component,
                            "capability": lease.get("capability"),
                            "ttlMs": lease.get("ttlMs"),
                            "uses": lease.get("uses")})
            # leases only appear at activation-body top level (a `let l = effect
            # lease …` prelude), but walk nested `if` branches defensively.
            for key in ("then", "else"):
                if step.get(key):
                    _walk(step[key], component)

    for comp in ir.get("components", []) or []:
        _walk(comp.get("body"), comp.get("name"))
    return out


class AdmitVerdict:
    """The outcome of an in-language `admit(source, granted)` crossing (roadmap
    item 330). The verdict IS the permission decision: the type judgment the
    admit gate made, handed back to the composition as data rather than raised.

    A REFUSED verdict (`admitted` False) carries the compile refusal as
    `message` — the repair signal a code-mode agent reads to fix its turn and
    try again — and never touches the running system. An ADMITTED verdict
    carries a `handle` whose crossings register into the ENCLOSING session's 245
    frame, so 245's commit/abort and 246's class→approval policy govern them
    uniformly with every other crossing in the session.
    """

    __slots__ = ("admitted", "message", "handle", "keys", "code", "plain")

    def __init__(self, admitted: bool, *, message: str | None = None,
                 handle: "AdmitHandle | None" = None,
                 keys: tuple[str, ...] = (), code: str | None = None,
                 plain: str | None = None) -> None:
        self.admitted = admitted
        self.message = message
        self.handle = handle
        self.keys = tuple(keys)
        self.code = code
        # issue #3498: the refusal's sentence for the turn's author
        self.plain = plain

    def as_dict(self) -> dict:
        return {"admitted": self.admitted, "message": self.message,
                "keys": list(self.keys), "code": self.code,
                "plain": self.plain}


class AdmitHandle:
    """A callable handle onto an admitted per-turn composition (roadmap item
    330). Its `call` runs the turn's provided operations through the SAME path a
    top-level `call` takes, so a granted-emission or witnessed-fs crossing the
    turn makes registers into the enclosing session's 245 frame — the whole
    point of the crossing: the per-turn actions are governed by the session's
    commit/abort, not a separate lifecycle the turn could escape into.

    The handle is BOUND to the generation that minted it (roadmap item 334). It
    dispatches by KEY NAME, and a key name is not a binding: `Session.swap`
    disposes the whole live composition and loads the successor, so the turn
    whose operations this handle names is gone, while the key it names can be
    re-provided by whatever the successor declares. Under `Gate.propose` the
    successor is AGENT-AUTHORED and writes its own component and key names, so
    an unbound handle hands the agent's implementation to a caller that asked
    for the turn's — authority the proposal was never granted, reached with no
    new extern and no ungranted service, i.e. past everything the
    untrusted-author profile checks. The binding is the generation's item-245
    owner, which is exactly the frame this docstring promises the crossings
    register into: `_install_session_owner` builds a FRESH owner for every
    generation that loads (`load`, `swap`'s successor, `_abort_swap`'s reloaded
    predecessor) and `_reset` drops it, while `_wire_turn` — additive, no
    generation change — leaves it alone, so sibling turns keep their handles.
    A handle whose owner is no longer the live one refuses `STALE_HANDLE`; it
    never dispatches into a composition it was not minted against."""

    def __init__(self, session: "Session", keys: tuple[str, ...]) -> None:
        self._session = session
        self.keys = tuple(keys)
        self._generation = session._generation
        # weak: a handle must not keep a dead generation's owner (and its
        # escrow) alive. A collected owner is a gone generation, which is the
        # refusing answer anyway, so the weak deref failing is fail-closed.
        owner = session._owner
        self._owner_ref = weakref.ref(owner) if owner is not None else None

    def _live(self) -> bool:
        owner = self._session._owner
        if owner is None or self._owner_ref is None:
            return False
        return self._owner_ref() is owner

    def call(self, key: str, method: str, args: list | None = None) -> dict:
        # the generation check comes FIRST: on a swapped-out turn the key check
        # below would pass (the successor may well provide the same key) and the
        # call would silently land in the successor.
        if not self._live():
            raise SessionError(
                f"admitted-turn handle refused: it was minted against "
                f"generation {self._generation} and that generation is no "
                f"longer live (the session is now at generation "
                f"{self._session._generation}). A `swap` — including the one "
                f"`Gate.propose` performs, and the `_abort_swap` that reverts "
                f"it — disposes the whole composition, so the turn this handle "
                f"names no longer exists; the key it names may be re-provided "
                f"by the successor, which under `propose` is agent-authored "
                f"code that writes its own key names. Dispatching would hand "
                f"that successor a call addressed to the turn, so this refuses "
                f"instead (item 334). Admit the turn again against the live "
                f"generation to get a handle onto it.",
                code="STALE_HANDLE")
        if key not in self.keys:
            raise SessionError(
                f"key {key!r} is not one the admitted turn provides "
                f"(provides: {', '.join(self.keys) or 'none'})")
        return self._session.call(key, method, args)


# How many generations the undo history retains (roadmap item 65,
# docs/generation-history.md). Every admitted change appends one snapshot; the
# oldest age out past this bound, so `undo --to` below the floor is refused
# honestly rather than silently reaching for a generation that is gone.
HISTORY_LIMIT = 64


# The in-memory origin key carrying a generation's disclosure provenance: the
# candidate-authored host-body entries the approval ticket names. It never
# enters a portable snapshot (those hold admission inputs only), and the server
# reads it back through the same spelling in `server._LIVE_HOST_BODIES`.
AUTHORED_HOST_BODIES_KEY = "_revl_authored_host_bodies"


def has_host_code(extern: dict) -> bool:
    """Whether `extern` carries host code: an inline or spliced body in
    `bodies`, or a host-module ref in `refs` (issue #3347). A ref is listed
    like a body: its pin says which bytes run, not that anyone reviewed them."""
    return bool(extern.get("bodies") or extern.get("refs"))


def host_code_of(extern: dict) -> tuple:
    """The host code `extern` runs, for comparing two generations: its
    verbatim bodies and its host-module refs (path, symbol, root kind and
    pinned sha256), so a ref whose pin moved reads as changed code."""
    return (extern.get("bodies") or {}, extern.get("refs") or {})


def host_body_entry(extern: dict) -> dict:
    """The disclosure record for one extern that carries host code.

    The server's live-body reader and the applied-generation provenance below
    both produce this record, so the fields a ticket names have one
    definition rather than one per producer.

    `backends` lists every backend the extern has host code on, inline or
    by host-module ref. `digests` maps each backend to a lowercase hex
    sha256: for a body in `extern["bodies"][backend]`, of the verbatim body
    string encoded as UTF-8 with no normalisation, so a one-byte change moves
    that backend's digest; for a ref in `extern["refs"][backend]`, the pinned
    sha256 of the host file the ref names (issue #3347). Its keys are in the
    same sorted order as `backends`. A record with any ref also carries
    `refs`, each ref backend's `path` and `symbol` (and `root` for an
    install-origin ref). Comparing two records by equality therefore sees a
    replaced host body, or a ref whose pin moved, as a changed record, which
    is the point: without it host code that changed under the same extern
    name, class and backends read as unchanged.
    """
    bodies = extern.get("bodies") or {}
    refs = extern.get("refs") or {}
    backends = sorted(set(bodies) | set(refs))
    entry = {"extern": extern.get("name"),
             "classification": extern.get("class"),
             "backends": backends,
             "digests": {backend: (hashlib.sha256(
                 bodies[backend].encode("utf-8")).hexdigest()
                 if backend in bodies else refs[backend].get("sha256"))
                 for backend in backends}}
    if refs:
        entry["refs"] = {
            backend: {"path": refs[backend].get("path"),
                      "symbol": refs[backend].get("symbol"),
                      **({"root": refs[backend]["root"]}
                         if refs[backend].get("root") else {})}
            for backend in sorted(refs)}
    return entry


def host_body_entries(ir: dict | None) -> list:
    """Every extern in `ir` that carries host code (a verbatim body or a
    host-module ref), as `{extern, classification, backends, digests}` plus
    `refs` for a ref. This is the surface G8 does not check inside (item 24)
    and the item-246 classifier never looks at."""
    out = []
    for extern in (ir or {}).get("externs") or []:
        if has_host_code(extern):
            out.append(host_body_entry(extern))
    return sorted(out, key=lambda entry: str(entry.get("extern")))


def _applied_host_bodies(running_ir: dict | None,
                         resulting_ir: dict | None) -> list:
    """The host code an apply installed or changed.

    A plan artifact carries a compiled composition, not the compile report the
    authoring door uses, so attribution here is by comparison: an extern whose
    bodies or refs differ from the running generation's entry for the same
    name (or is new) is host code this apply put in place. Host code the
    apply left untouched is not part of its disclosure.
    """
    before = {entry.get("name"): entry
              for entry in (running_ir or {}).get("externs") or []}
    applied = []
    for extern in (resulting_ir or {}).get("externs") or []:
        if not has_host_code(extern):
            continue
        prior = before.get(extern.get("name")) or {}
        if host_code_of(prior) == host_code_of(extern):
            continue
        applied.append(host_body_entry(extern))
    return sorted(applied, key=lambda entry: str(entry.get("extern")))


def _applied_generation_origin(origin: dict | None, running_ir: dict | None,
                               resulting_ir: dict | None,
                               authored_host_bodies: list | None = None) -> dict:
    """The origin of an applied generation, with post-apply provenance.

    The admission inputs stay on the origin so a snapshot or a later edit can
    still see what the session holds; only the disclosure member is replaced.
    It records the bodies the pre-apply generation already disclosed and the
    resulting composition still holds (refreshed from the resulting IR, so a
    changed classification does not stay stale), plus the candidate bodies
    carried by the plan artifact. A prior disclosure is carried only when the
    body itself is unchanged. Older artifacts have no source map, so their
    changed bodies retain the conservative comparison fallback.
    """
    live = {entry.get("name"): entry
            for entry in (resulting_ir or {}).get("externs") or []}
    running = {entry.get("name"): entry
               for entry in (running_ir or {}).get("externs") or []}
    carried = []
    for entry in ((origin or {}).get(AUTHORED_HOST_BODIES_KEY) or []):
        current = live.get(entry.get("extern")) or {}
        previous = running.get(entry.get("extern")) or {}
        if (not has_host_code(current)
                or host_code_of(previous) != host_code_of(current)):
            continue
        carried.append(host_body_entry(current))
    merged = {entry.get("extern"): entry for entry in carried}
    applied = (_applied_host_bodies(running_ir, resulting_ir)
               if authored_host_bodies is None else authored_host_bodies)
    for entry in applied:
        current = live.get(entry.get("extern")) or {}
        if not has_host_code(current):
            continue
        entry = host_body_entry(current)
        merged[entry["extern"]] = entry
    return {**(origin or {}), AUTHORED_HOST_BODIES_KEY: sorted(
        merged.values(), key=lambda entry: str(entry.get("extern")))}


# Issue #1444: the session fields a `load` that does not succeed leaves as they
# are, instead of putting back. Everything else on the session is restored,
# including fields that do not exist yet: see `_LoadCheckpoint`. A `swap` that
# fails before its teardown is put back the same way, with the same exceptions
# and for the same reasons (issue #1446).
#
# Each entry is here because rolling it back would be WRONG, not merely
# unnecessary. They are all things that only ever move one way, and a failed
# load is cheap for an agent to trigger, so a rollback of any of them would be
# a way to move it back on demand.
_SURVIVES_A_FAILED_LOAD = frozenset({
    # The session clock is ratcheted (roadmap 427 F8): a reading never goes
    # below the floor. Restoring the floor, or dropping the anchor so the next
    # read re-samples the wall clock, is a rewind, which that item calls a
    # grant-resurrection primitive.
    "_clock_anchor", "_clock_floor_ms",
    # The E-Stop latch (item 443). A halt raised while the load was running
    # still stands after it fails.
    "_halted",
    # The approval record (item 246, 344, 251, 471). The activation and lease
    # gates write it before anything boots, on purpose: a ticket the load raised
    # has to stay answerable (`revl_approve` refuses a hash not in `_tickets`),
    # and a spend is committed durably BEFORE the activation body can fire it
    # (consume-before-fire), so an activation that then fails may already have
    # crossed. Rolling these back would refund a yes that was used.
    # `_auto_spend` in particular is created on a rule's first materialization,
    # so restoring it would hand a failed load a fresh budget every time.
    "_tickets", "_ticket_rounds", "_ticket_refusals", "_ledger", "_grants",
    "_grants_consumed",
    # issue #1706: who raised each ticket. A ticket the failed load raised
    # stays answerable, so its raiser has to stay known, or the raiser could
    # approve it.
    "_ticket_proposers",
    # issue #3216: whose asking of each ticket no yes has answered yet
    "_ticket_pending_raisers",
    # issue #1781: the per-id spend index rides with the spends it numbers
    "_spend_uses",
    "_approval_grants", "_approval_records", "_auto_spend", "_auto_consumed",
    "_quorums", "_quorum_receipts",
    # The agent-loop axes (issue #1738). They count what the session did,
    # refusals included, and a count that a failed load could take back would
    # be one an agent can lower on demand.
    "_loop_axes",
    # The event loop the load ran on. It is plumbing, not composition state, and
    # putting back `None` would orphan an open loop rather than undo anything.
    "_loop",
})


class _LoadCheckpoint:
    """The whole session as it was before a `load`, to put back if it fails.

    `load` cannot build the new composition off to the side and swap it in at
    the end. Activation has to run against the LIVE session (the admit and
    reflect bridges, the session owner, the approval ledger and the clock all
    call back into it), and emission has to stay after the approval gates,
    because emitting executes the generated module and resolves its bound
    secrets into it, which must not happen for a composition the gates have not
    cleared. So the load mutates the session as it goes, and this is what makes
    that safe.

    It captures the whole instance namespace, not a list of fields: a field
    someone adds next month is restored without anyone touching this class,
    and so is one a failed load creates. Containers are captured one level
    deep, because several load steps fill an existing dict in place rather than
    rebinding it. The only exceptions are `_SURVIVES_A_FAILED_LOAD`.

    Two module-level bindings `load` makes are process state rather than
    session state, so they are captured here too: the `admit` and `reflect`
    bridges.

    `swap` takes one too, for the part of a swap that runs before the teardown
    (issue #1446). Past the teardown the running generation is gone, and it is
    `_abort_swap` that brings it back."""

    def __init__(self, session: "Session") -> None:
        from . import admit_bridge, reflect_bridge  # noqa: PLC0415
        self._namespace = dict(vars(session))
        self._contents = {}
        for name, value in self._namespace.items():
            contents = _container_copy(value)
            if contents is not None:
                self._contents[name] = contents
        self._bridges = [(bridge, bridge.current())
                         for bridge in (admit_bridge, reflect_bridge)]
        self.had_no_loop = self._namespace.get("_loop") is None

    def restore(self, session: "Session") -> None:
        live = vars(session)
        for name in [n for n in live if n not in self._namespace]:
            if name not in _SURVIVES_A_FAILED_LOAD:
                del live[name]
        for name, value in self._namespace.items():
            if name in _SURVIVES_A_FAILED_LOAD:
                continue
            live[name] = value
            if name in self._contents:
                _refill(value, self._contents[name])
        for bridge, bound in self._bridges:
            bridge.bind(bound)


def _name_the_candidate(exc: BaseException, ir: dict) -> None:
    """Record on a ticket raised while `ir` was booting that the ticket is
    about `ir`. A yes to it admits `ir`'s host code, and the server has to show
    the operator that code, not the running composition's. Every path that
    boots a composition (load, swap, and so edit, repair, restore, rollback and
    undo) goes through `load` or `swap`, so this covers them all. The innermost
    boot names it: a ticket that already names a candidate keeps it."""
    if isinstance(exc, ApprovalRequired) and exc.candidate is None:
        exc.candidate = ir


#: How many rendered documents a session keeps (issue #3383): enough for undo
#: and redo across a few generations and for a reverted edit, small enough that
#: the table never grows with the session.
RENDER_CACHE_SIZE = 4


class _PlainPickler(pickle.Pickler):
    """Pickles plain data and refuses everything else. `reducer_override` is
    not called for exact dicts, lists, tuples, strings, numbers, booleans and
    None, so any other object (a dict subclass, a custom instance, whose
    pickle might not carry everything an emitter reads) raises here."""

    def reducer_override(self, obj):
        raise pickle.PicklingError(f"not plain data: {type(obj).__name__}")


def _ir_bytes(ir: dict) -> bytes | None:
    """`ir` as bytes that are equal only for documents the emitter cannot tell
    apart, or None when there is no such spelling (then nothing is cached).

    A pickle, not the canonical JSON: the JSON spelling sorts keys and folds a
    tuple into a list, and the emitter reads both the order of a dict and the
    type of a value. Equal pickles mean equal types, values, key order and
    sharing, so an equal key can only name an equal document; two equal
    documents built differently may still pickle apart, which costs a render,
    never a wrong one."""
    out = io.BytesIO()
    try:
        _PlainPickler(out, protocol=5).dump(ir)
    except Exception:  # noqa: BLE001 - anything unpicklable is just not cached
        return None
    return out.getvalue()


@dataclasses.dataclass(frozen=True)
class _Rendered:
    """A document rendered by the py emitter for a load or a swap: its source
    text, the code object an earlier generation compiled from that text (None
    until one has), and the render cache key it is kept under (None when the
    document has no key, and then it is not kept)."""
    source: str
    code: object = None
    key: tuple | None = None
    # issue #3597: the sha256 of `source` when a host offered it
    # (`Session.offer_render`) and this session did not render it
    offered: str | None = None


class _RenderCache:
    """The rendered text and compiled code of the last `RENDER_CACHE_SIZE`
    documents a session loaded or swapped in (issue #3383).

    The key is everything the render and the compile read: the document (as
    `_ir_bytes`), a digest of the emitter (`_emitter_digest`), and the emitter
    module and its `emit` function (held, compared by identity, so a reloaded
    or replaced emitter misses). The compile reads only the text, the file name
    (renamed on reuse, `run.renamed_code`) and the process's own interpreter
    flags. Nothing about a generation is kept: each one still gets its own
    module and namespace, and every gate still runs on every swap.

    A class of its own and not a dict, so `_LoadCheckpoint` leaves it as it is:
    what it holds is right for its key whether or not the load that rendered it
    went on to succeed."""

    def __init__(self, size: int = RENDER_CACHE_SIZE) -> None:
        self.size = size
        self._entries: list[tuple[tuple, str, object, str | None]] = []

    def __len__(self) -> int:
        return len(self._entries)

    @staticmethod
    def key(emitter, ir: dict) -> tuple | None:
        document = _ir_bytes(ir)
        if document is None:
            return None
        emit = getattr(emitter, "emit", None)
        return (hashlib.sha256(document).digest(),
                _emitter_digest(emitter, emit), emitter, emit)

    def get(self, key: tuple | None) -> tuple[str, object, str | None] | None:
        if key is None:
            return None
        for index, (held, source, code, offered) in enumerate(self._entries):
            if _same_key(held, key):
                self._entries.append(self._entries.pop(index))
                return source, code, offered
        return None

    def put(self, key: tuple | None, source: str, code,
            offered: str | None = None) -> None:
        """Keep `source` and `code` under `key`. `offered` is the sha256 of
        `source` when a host handed it in (issue #3597); it stays with the
        entry for as long as the entry is kept."""
        if key is None or code is None:
            return
        self._entries = [entry for entry in self._entries
                         if not _same_key(entry[0], key)]
        self._entries.append((key, source, code, offered))
        del self._entries[:-self.size]


_SLO_COMPOSITION_LINE = re.compile(r"^[ \t]*composition\b", re.MULTILINE)
_SLO_CLAUSE_HEAD = re.compile(r"^[ \t]*slo\s*\{", re.MULTILINE)


def _declares_slo(text: str) -> bool:
    """Whether `text` can declare a contract: a line starting `composition` and
    a line starting `slo` followed by `{`, the clause head the parser reads
    (issue #3597). A cheap pre-check, never the answer: a file that passes is
    still parsed, and a file that fails it holds no `slo` block. A file that
    only names `slow` or `slot` fails it. The clause head must start a line, as
    the owner's direction says, so a whole composition written on one line is
    not found by this pre-check."""
    return bool(_SLO_COMPOSITION_LINE.search(text)
                and _SLO_CLAUSE_HEAD.search(text))


def _same_key(held: tuple, key: tuple) -> bool:
    return (held[0] == key[0] and held[1] == key[1]
            and held[2] is key[2] and held[3] is key[3])


@functools.lru_cache(maxsize=4)
def _emitter_digest(emitter, _emit) -> bytes:
    """A digest of what a render and its compile read besides the document
    (issue #3423): the emitter module's text, every `.py` of the revl package
    with the Python version (`compiler_digest`) and the `-O` level. Without
    readable sources it is random, so no other process can name it.

    The files are read at first use, once per process (the emitter's text once
    per `emit` function), so a revl replaced on disk while a process runs is
    not detected."""
    try:
        with open(emitter.__file__, "rb") as handle:
            text = handle.read()
    except (AttributeError, OSError, TypeError):
        text = None
    if text is None or not has_sources():
        return os.urandom(32)
    head = f"{compiler_digest()}\0optimize={sys.flags.optimize}\0"
    return hashlib.sha256(head.encode() + text).digest()


@dataclasses.dataclass(frozen=True)
class _SwapPlan:
    """What `Session._plan_swap` settled before the teardown, for `_cut_over`:
    the running IR, the successor's class map and rendered source, and the
    instance and hand-off state captured while the running generation was
    still live."""
    old_ir: dict
    new_map: dict
    rendered: _Rendered
    pre: dict
    handoff_pre: dict
    pre_resolved: set
    # issue #1751: the components gen N was ALREADY running PENDING (an unmet
    # requirement, e.g. an ambient host service this host does not supply)
    pre_pending: frozenset = frozenset()
    # issue #2510: the successor is agent-authored (what the compile reported
    # about its origins: `migrate="declared"`, or text that arrived over the
    # transport whatever the authoring-trust config), so a hand-off from a frame
    # that spans realms starts cold (`_restore_provider_state`)
    agent_authored: bool = False
    # the `migrate` label that captured `pre`, named in the migration report so
    # a declared swap does not report itself as generational (issue #2673)
    policy: str = "generational"
    # issue #3293: under `handoff_back` (an undo) only these captured slots may
    # cross back; None keeps the forward-swap rule in `_restore_provider_state`
    handoff_carry: frozenset | None = None


def _container_copy(value):
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, list):
        return list(value)
    if isinstance(value, set):
        return set(value)
    return None


def _refill(container, contents) -> None:
    """Put `contents` back into `container` in place, so anything else holding
    the same object sees the restored contents too."""
    if isinstance(container, list):
        container[:] = contents
    else:
        container.clear()
        container.update(contents)


def _emitter_refused(refusal: BaseException) -> "SessionError":
    """The py emitter's refusal, as the `SessionError` the transport reports
    as `category: "session"` (issue #1406)."""
    return SessionError(f"the py emitter refused this composition: {refusal}")


def _close_abandoned_loop(loop) -> None:
    """Close the event loop of a Session that was collected (issue #1720)."""
    if not loop.is_closed() and not loop.is_running():
        loop.close()


def _backend():
    """Import the cordis-py runtime, with the same guidance `revl run` gives."""
    backend_dir = backends_root() / "python"
    try:
        emit = python_backend_emitter()
        import runtime as runtime_mod  # noqa: PLC0415
        from cordis import Context  # noqa: PLC0415
        from cordis.fiber import FiberState  # noqa: PLC0415
    except ModuleNotFoundError as exc:
        raise SessionError(
            f"the cordis-py runtime is not installed ({exc.name!r} missing) — "
            f"set it up with `sh {backend_dir / 'setup.sh'}` and run the server "
            f"as `revl mcp …` (the `setup.sh`-installed console script, the "
            f"documented happy path) or, with the venv's interpreter "
            f"explicitly, `{venv_python(backend_dir / '.venv')} -m revl mcp …` "
            f"(issue #317 closes most of `-m`'s CWD-shadowing window; `revl` "
            f"closes the rest)"
        ) from exc
    return emit, runtime_mod, Context, FiberState


def replay_module():
    """The backwards-replay engine (`backends/python/replay.py`).

    Imported on its own path because it needs no cordis: the timeline, the
    step-back and the forward plan are pure python over the accumulator, so
    they can be exercised without a runtime installed.
    """
    backend_dir = backends_root() / "python"
    if str(backend_dir) not in sys.path:
        sys.path.insert(0, str(backend_dir))
    import replay  # noqa: PLC0415 — backend import after path setup

    return replay


def _activation_error():
    """The `run.ActivationError` type, imported lazily (importing `run` pulls
    cordis). Used by `load`/`swap` to catch a deferred activation that did not
    complete and convert it into a `SessionError` (roadmap item 372)."""
    from ..run import ActivationError  # noqa: PLC0415 — lazy: run imports cordis

    return ActivationError


def _component_config(ir: dict, config: dict, name: str) -> dict:
    """`run.component_config`: a component's composition row config under the
    host-supplied table (issue #3484)."""
    from ..run import component_config  # noqa: PLC0415 (lazy: run imports cordis)

    return component_config(ir or {}, config, name)


def _configure_rows_from_host(ir: dict, config: dict | None) -> dict:
    """`composition.configure_rows_from_host` (issue #3484)."""
    from ..composition import configure_rows_from_host  # noqa: PLC0415

    return configure_rows_from_host(ir, config)


def _capturing_driver_class():
    """`run._Driver`, with its trace captured instead of printed."""
    from ..run import _Driver  # noqa: PLC0415 — lazy: importing run pulls cordis

    class _CapturingDriver(_Driver):
        def __init__(self, *args, **kwargs):
            from ..fault import _HostResources  # noqa: PLC0415
            self.events: list[dict] = []
            # issue #1859: every host-stub event of the driver's life is
            # paired as it is logged, never drained, so teardown can name each
            # acquire with no release. Issue #3382: only the handles still
            # open are kept, not the events themselves.
            self.host_resources = _HostResources()
            super().__init__(*args, **kwargs)

        def _log(self, channel: str, subject: str, detail: str = "") -> None:
            self.events.append({"channel": channel, "subject": subject,
                                "detail": detail})
            if channel == "host":
                self.host_resources.record(f"{subject} {detail}".rstrip())

        def drain_events(self) -> list[dict]:
            events, self.events = self.events, []
            return events

    return _CapturingDriver


def _handoff_slot(comp: dict, key: str) -> tuple:
    """The slot a hand-off provider's state is captured under and claimed
    from: `(key, placement)`, where `placement` maps EVERY key the component
    provides or requires to its realm (`None` for shared), as a frozenset of
    `(key, realm)` pairs. The capture takes the whole activation frame, every
    resource, including the stores behind keys other than the hand-off key,
    so the slot records where each of them is served, shared keys included:
    a successor that adds a shared key over the same frame is placed
    differently (issue #2510)."""
    iso = comp.get("isolate") or {}
    keys = (set(comp.get("provides") or {}) | set(comp.get("requires") or {})
            | set(iso))
    return (key, frozenset((k, iso.get(k)) for k in keys))


def _frame_spans_realms(placement: frozenset) -> bool:
    """Whether a frame places its keys in more than one realm (shared counts
    as one). Its resources are matched to the successor's by position, so an
    equal placement does not bind a store to the key it serves."""
    return len({realm for _k, realm in placement}) > 1


def _slot_realm(slot: tuple):
    """The realm the slot's hand-off key is placed in, `None` for shared."""
    key, placement = slot
    return dict(placement).get(key)


def _handoff_label(slot: tuple) -> str:
    """The swap report's name for a hand-off slot: the bare key in the shared
    realm (unchanged from item 53), `key in realm("r")` in an isolated one."""
    realm = _slot_realm(slot)
    return slot[0] if realm is None else f'{slot[0]} in realm("{realm}")'


def _placement_text(placement: frozenset) -> str:
    if not placement:
        return "no keys"
    return ", ".join(f"{k} shared" if r is None else f'{k} in realm("{r}")'
                     for k, r in sorted(placement, key=lambda kr: kr[0]))


def _handoff_entry(slot: tuple, entry: dict) -> dict:
    """`entry` with the slot's realm added when the hand-off key is isolated
    (the shared-realm shape stays as item 53 reported it)."""
    realm = _slot_realm(slot)
    if realm is not None:
        entry["realm"] = realm
    return entry


def _handoff_cold_report(successors: dict, pre: dict) -> dict:
    """Report entries for the successors that declare a `handoff` but start
    cold because the capture is not theirs to take (issue #2510): two or more
    claim one captured slot, or the key was captured only under a different
    placement. `reason` is `realm` when the hand-off key itself moved realm,
    `placement` when another key of the frame did."""
    report: dict = {}
    for slot, comps in successors.items():
        key, placement = slot
        names = [c["name"] for c in comps]
        if slot in pre:
            if len(comps) < 2:
                continue
            reason, note = "ambiguous", (
                f"{len(comps)} successors accept the state of `{key}` under "
                f"the same placement; it is copied to none of them")
        else:
            others = [s for s in pre if s[0] == key]
            if not others:
                continue
            same_realm = any(_slot_realm(s) == _slot_realm(slot) for s in others)
            reason = "placement" if same_realm else "realm"
            ran = "; ".join(sorted(_placement_text(s[1]) for s in others))
            note = (f"the running state of `{key}` was captured from a frame "
                    f"placed as ({ran}); this successor is placed as "
                    f"({_placement_text(placement)}). State does not cross a "
                    f"placement change, so this successor starts cold")
        report[_handoff_label(slot)] = _handoff_entry(slot, {
            "component": names[0] if len(names) == 1 else names,
            "migrated": False, "reason": reason, "note": note})
    return report


def _settle_undo_carry(dropped: dict, held: list[str], back: dict,
                       handoff: dict | None, to: int) -> None:
    """Issue #3293: settle a completed undo's `stateDropped` against what
    really crossed. The plan lists as `carried` every running component with
    a compatible hand-off in the restore direction, but the restore can still
    start a slot cold (the multi-realm rule, or a resource vector that does
    not match). Each such component moves from `carried` to `components`, and
    the note is rewritten to name it. `back` is `_handoff_back_pairs` for the
    undo, `held` the running components that held live state."""
    cold = {entry.get("component") for entry in (handoff or {}).values()
            if isinstance(entry, dict) and entry.get("migrated") is False}
    planned = dropped.get("carried") or []
    moved = [name for name in planned if back.get(name) in cold]
    if not moved:
        return
    carried = [name for name in planned if name not in moved]
    dropped["components"] = sorted(set(dropped["components"]) | set(moved))
    if carried:
        dropped["carried"] = carried
    else:
        dropped.pop("carried", None)
    lost = [name for name in held if name not in back or name in moved]
    dropped["note"] = undo_dropped_state_note(lost, to, done=True,
                                              carried=carried)


def _resource_mismatch(key: str, resources: list, captured: list) -> str | None:
    """Why a captured resource vector cannot be re-seated onto `resources`
    (a different count, or a resource of a different type at some position),
    or None when it can. The defence-in-depth half of item 53's check: the
    declared shapes are already proved compatible."""
    if len(resources) != len(captured):
        return (f"provider of {key!r} held {len(captured)} stateful "
                f"resource(s); the successor acquires {len(resources)}, so "
                f"state cannot migrate without dropping or inventing one")
    for pos, (res, (old_type, _snap)) in enumerate(zip(resources, captured)):
        if type(res) is not old_type:
            return (f"provider of {key!r}: resource #{pos} was "
                    f"{old_type.__name__}, the successor acquires "
                    f"{type(res).__name__}, and retyped state cannot migrate")
    return None


def _handoff_acceptors(ir: dict) -> dict:
    """`{slot: [component, ...]}` for every non-template component in `ir` that
    declares a `handoff` (item 53), keyed like `_capture_provider_state`'s
    slots so old and new providers correlate by what they provide and where."""
    templates = set((ir.get("manifest") or {}).get("templates") or [])
    out: dict = {}
    for comp in ir.get("components") or []:
        if comp.get("name") in templates:
            continue
        handoff = comp.get("handoff")
        if isinstance(handoff, dict) and handoff.get("key"):
            out.setdefault(_handoff_slot(comp, handoff["key"]), []).append(comp)
    return out


def _handoff_back_pairs(old_ir: dict, new_ir: dict) -> dict[str, str]:
    """Issue #3293: the running providers whose live state an undo carries back.

    A forward swap threads a `handoff` from predecessor to successor when the
    successor's declared shape ACCEPTS the predecessor's (`compatible(accepted,
    exported)`). An undo runs that exchange in the other direction: the running
    generation is the one being left, the restored generation is the one
    accepting its state. So a running component is carried back only when the
    restored generation declares exactly one `handoff` on the same slot and
    that accepted shape is compatible with the running provider's exported one
    in THIS direction. Anything else (no acceptor, an ambiguous one, or a shape
    that does not accept the running state) stays cold, exactly as before.

    Returns `{running component name: restored component name}`."""
    acceptors = _handoff_acceptors(new_ir or {})
    templates = set(((old_ir or {}).get("manifest") or {}).get("templates") or [])
    out: dict = {}
    for comp in (old_ir or {}).get("components") or []:
        if comp.get("name") in templates:
            continue  # F5: a template's state is the per-instance path
        handoff = comp.get("handoff")
        if not isinstance(handoff, dict) or not handoff.get("key"):
            continue
        claimants = acceptors.get(_handoff_slot(comp, handoff["key"])) or []
        if len(claimants) != 1:
            continue
        accepted = (claimants[0].get("handoff") or {}).get("type")
        if not compatible(accepted, handoff.get("type")):
            continue
        out[comp["name"]] = claimants[0].get("name")
    return out


class Session:
    """One live composition, driven step by step.

    One session runs at a time per process (issue #3380). The Python runtime
    keeps part of the running session's state in process-wide slots (the
    live-instance registry, the clock, the frame table; the session owner,
    host trace and activating stack are per session), so sessions on
    different threads take turns: a `load`, `swap`, `call` or any
    other step that drives the session's loop waits while another session's
    step runs on another thread, and fails with a `SessionError` (code
    ``SESSION_BUSY``) naming the holder after 30 s. A step of a second session
    started on the thread that holds the turn (from inside a method body, say)
    fails at once; a host body that boots one on a worker thread it joins
    lends it the turn (`_lend_turn`). `estop` does not wait."""

    # issue #3417: drive the session on the host's own running loop. True by
    # default where the page's event loop is always the running one
    # (`sys.platform == "emscripten"`, Pyodide, no JSPI, no worker thread);
    # a native host inside its own running loop (a notebook) may set it per
    # session. When true, `_loop_for_drive` makes an `InlineLoop`: a
    # selector-less loop that steps the host's running loop aside for as long
    # as it runs, instead of a loop of its own that `run_until_complete`
    # would refuse to nest. False keeps the default selector loop and the
    # refusal under a running loop.
    inline_loop: bool = sys.platform == "emscripten"

    def __init__(self, *, max_text: int | None = None,
                 max_list: int | None = None) -> None:
        # issue #3426: the memory bound a host gives this session — the
        # longest text (`max_text`, in chars) and the longest list
        # (`max_list`, in items) ONE call may build. Installed in the runtime
        # while each `call` runs; a call that would pass it faults with the
        # runtime's `MemoryBoundError` instead of allocating. None (the
        # default) leaves calls unbounded, exactly as before.
        if max_text is not None and (not isinstance(max_text, int)
                                     or isinstance(max_text, bool)
                                     or max_text <= 0):
            raise ValueError("max_text must be a positive int or None")
        if max_list is not None and (not isinstance(max_list, int)
                                     or isinstance(max_list, bool)
                                     or max_list <= 0):
            raise ValueError("max_list must be a positive int or None")
        self._max_text = max_text
        self._max_list = max_list
        self._loop: asyncio.AbstractEventLoop | None = None
        # issue #3444: the thread idling in `run_owner_loop`, and the future
        # whose result ends that idle; None otherwise
        self._owner_thread: int | None = None
        self._owner_stop: asyncio.Future | None = None
        # the drives in flight on that loop: task -> (coroutine, waiter)
        self._owner_tasks: dict = {}
        # issue #3813: set by `serve_concurrently` (`revl serve --http` without
        # an operator listener). While it holds and the loop idles on its
        # owner thread (#3444), several request threads may dispatch into
        # this one session at once instead of taking the turn exclusively
        self._concurrent_serve = False
        self._driver = None
        # issue #3383: the rendered text and compiled code of the last few
        # documents loaded or swapped in, so a swap back onto one skips both
        self._renders = _RenderCache()
        # issue #3597: the sha256 of the offered text the generation being
        # booted runs, for `_record_generation`; None when it rendered its own
        self._render_offered: str | None = None
        # item 457: the emitted module of the live generation (set at load), so a
        # caller can rebuild native ADT/Result case instances from the canonical
        # wire encoding. None until a composition is loaded.
        self._module = None
        self.ir: dict | None = None
        self.previous: dict | None = None  # the generation `rollback` restores
        self.config: dict = {}
        self.recorder = None  # replay.Recorder, when loaded with record=True
        # roadmap item 473 (issue #825), the LIVE PRODUCER. `revl.slo` is the
        # whole decision; these five members are the seam that runs it from
        # inside a running generation instead of over a recorded trace after
        # the fact. All inert for a composition that declares no `slo` block.
        self._slo_ir: dict | None = None      # the document the contract is read off
        self._slo_composition: str | None = None  # the document a divert re-resolves
        # issue #3597: the contract was named by `configure_slo`, so `load` and
        # `swap` do not look for another
        self._slo_explicit = False
        self._slo_latch: str | None = None    # where a pause/halt is written
        self._slo_signer: str | None = None   # the receipt's `signer` member
        self._slo_last: dict | None = None    # the last verdict this session took
        self._slo_cursor = 0                  # where the LIVE generation's trace starts
        self._slo_decisions = 0               # where the LIVE generation's completions start
        self._slo_paused: dict | None = None  # the pause this session's contract armed
        # the session commit-state owner (roadmap item 245): the deferral queue,
        # the discharge escrow, and the live-frame registry — the gate target the
        # commit verb derives. A `runtime.SessionOwner`, created at load. None
        # when nothing is loaded.
        self._owner = None
        # the admission inputs that produced the live composition — the
        # *sources*, kept so the composition can be snapshotted for
        # re-admission (docs/persistence.md). None when a composition was
        # loaded without them (e.g. a hand-built IR); such a session cannot be
        # snapshotted, because there is nothing to replay through the gate.
        self.origin: dict | None = None
        self.previous_origin: dict | None = None  # origin `rollback` restores
        # issue #3293: the authorship of `previous`, which `rollback` restores
        # and records with the generation it makes. Unknown reads as agent.
        self.previous_agent_authored: bool = True
        # the retained generation history (roadmap item 65). `previous` above is
        # the depth-1 slot `rollback` uses and keeps its old semantics; this is
        # the deep version: every admitted change (load, swap, undo) appends a
        # generation snapshot here, so `undo` can return to N−1 and `undo --to`
        # to any still-retained generation — each undo itself a gated change.
        # Each entry is `{generation, snapshot, ir, origin, createdAt}` where
        # `snapshot` is a persist re-admittable bundle (None when the generation
        # was loaded without sources — an undo to it is then refused, never
        # rehydrated past the gate). See docs/generation-history.md.
        self._history, self._former_realms = [], {}  # #2586: _record_generation
        # the server-side working source an agent edits with `revl_edit`
        # (deltas, not documents — docs/mcp-bridge.md, roadmap item 50). None
        # means "no uncommitted edits": the working source re-derives from
        # `origin`, i.e. from what is actually running. It is set only while an
        # edit has advanced the source but not yet swapped (open holes remain),
        # and cleared on every generation change below, since a swap/rollback
        # makes any older draft stale.
        self.draft: dict | None = None
        # which generation is live: a fresh boot is 1, every swap/rollback moves
        # it on. This is the "which world" a live query answers for — see
        # `live_state` and docs/queries.md §9.
        self._generation = 0
        # the surface epoch (two-phase-admission Slice 0,
        # docs/design/460-two-phase-admission-forward-recovery.md §3): a monotonic
        # counter that increments at EVERY class-map install — `load`, `swap`
        # (so `rollback`/`undo`, which route through it), and `_wire_turn`. It is
        # the finer key the generation number leaves open: `_generation` does NOT
        # move on `_wire_turn` (426 §5.2, an `add` layer is "incremental, no
        # generation change"), yet `_wire_turn` REBUILDS the class map, so the
        # SURFACE a decision was checked against can change while the generation
        # holds. The epoch closes that gap: the generation says which composition
        # is live, the epoch says which surface (class map, auto-approve rules,
        # cache index, candidate hashes) is live. Slice 0 COMPUTES it and the
        # content digests (`_surface_digests`) but nothing yet DRIVES recovery off
        # them (the #268 compute-but-do-not-yet-decide discipline); Slices 1-3
        # add the decision record, the stage records and forward recovery.
        self._surface_epoch = 0
        # issue #4397 (PERF-48): the memo `_surface_digests` serves repeated
        # reads from. None until the first read; the key and why it is the
        # exact inputs rather than the counters alone are spelled out on that
        # method.
        self._surface_digests_cache = None
        # the agent-sandbox profile (roadmap item 33): a `revl.policy.Policy`
        # whose `mcp` allow-list bounds what agent-generated code admitted here
        # may reach — "agent output may reach [llm, kv*] and nothing else",
        # enforced at load/swap as a machine-checked invariant instead of a
        # review convention. None = no sandbox (the default).
        self.sandbox = None
        # item 290, §4: gauntlet dossiers this session produced, keyed by the
        # (component name, content digest) the run GRADED -> the
        # `mcp.gauntlet.run` dossier, so a `mcp requires evidence [gauntlet
        # admissible]` rule can threshold the operator-run session gauntlet at
        # admission. Operator-produced at evaluation time, so it needs no
        # attestation root. Populated by the gauntlet verb; empty until a
        # candidate has been graded. The digest is the binding: a name alone
        # would let a draft that was never graded ride in on a different draft's
        # verdict (see `gauntlet.component_digest`).
        self._gauntlet_dossiers: dict = {}
        # the bound operator identity (roadmap item 55): a `revl.mcp.operator.
        # Operator` whose grants bound which management verbs this session may
        # call, over which components and realms. None = no profile: every verb
        # is ungated (today's root-over-transport), so nothing breaks. Set at
        # serve time from `--operator-profile`; the gate lives in the mcp verb
        # dispatch (`revl.mcp.server`), not here — this is only the binding.
        self.operator = None
        # every operator the served profile declares (roadmap item 471, issue
        # #979): the `revl.mcp.operator.OperatorRegistry` `self.operator` was
        # selected out of. `self.operator` is the one identity the SESSION runs
        # as; this is what a cast attributed to a DIFFERENT operator is checked
        # against, and it is the only thing standing behind a multi-party vote
        # that the caller did not choose. None = no profile bound, in which case
        # a session has exactly one identity and a cast naming a second one is
        # refused rather than believed (`revl.mcp.quorum.resolve_cast`).
        self.operator_registry = None
        # component leases (roadmap item 61): operator-scoped, TTL-bound claims
        # on component *names* that govern who may *replace* a component (never
        # a lock on the running one, which keeps serving). The book is pure
        # bookkeeping over the clock (`revl.mcp.leases`); the claim/advisory/
        # enforced wiring lives in the mcp verb dispatch, surfaced below in
        # `state`. Empty by default, so a single-agent session is unchanged.
        from .leases import LeaseBook  # noqa: PLC0415 — no cordis, additive
        self.leases = LeaseBook()
        # the auto-approve policy (roadmap item 246, docs/design/246-auto-approve.md).
        # None = OFF: the decision in `call`/load/swap returns ungated and every
        # call proceeds — today's behaviour, byte for byte (the item-55 clause).
        # "auto" enables the second orthogonal gate: class (a) auto-approves
        # silently, (b) auto-approves and enumerates at commit, (c) prompts per
        # call via the ticket two-step. Set at serve time
        # (`revl mcp serve --approval-policy auto`).
        self.approval_policy = None
        # issue #3430: set by a face that serves this session (`revl serve
        # --http`). `served_surface_check(ir)` says why the face, whose routes
        # and public surface are bound at boot, cannot serve a successor, or
        # None. A swap (and so an undo or rollback) it refuses leaves the
        # running generation untouched, as `run --watch` refuses an edit its
        # boot-bound hosts cannot serve (issue #1569).
        self.served_surface_check = None
        # issue #2690: the operator-configured attempt budget for the
        # check/admit loop (`revl mcp serve --attempt-limit N`). None = no
        # limit, so refusals carry no `attemptsRemaining` at all. Advisory:
        # the counter never changes admission.
        self.attempt_limit = None
        # issue #2690: moved by every fresh load, so the attempt count is per
        # unit of work and a reload starts it again even when the generation
        # number restarts at 1.
        self._load_epoch = 0
        # issue #2852: the content handles a producing verb minted, keyed by
        # the content's digest and holding the text plus the unit of work it
        # was minted in (mcp/artifacts.py). In memory only: a handle names
        # bytes the session already holds, so there is nothing to persist and
        # nothing a restart should re-admit.
        self.artifacts: dict = {}
        # issue #1708: the receipts `act` records, one per proposed action, in
        # order. The commit manifest lists them; teardown drops them
        self._actions: list = []
        # issue #1752: what a counterfactual needs beside the receipts, kept in
        # memory only: each action's call (its own caller's arguments, never
        # written to the manifest or the WAL), and the ticket approvals minted
        # between actions, keyed by how many actions preceded them
        self._act_calls: list = []
        self._act_approvals: dict = {}
        self._act_grants = 0
        # issue #1706: separation of duties for a single-approver ticket. When
        # set, the identity that raised a ticket (`_operator_token()` at the
        # asking) cannot approve it: with no operator profile both are the
        # session itself, so the session can raise tickets but never answer
        # them. `revl mcp serve` sets it whenever its gate is on; a quorum
        # ticket already refuses its proposer (`_cast_vote`).
        self.approval_separation = False
        # issue #1706: ticket hash -> every identity that has raised it. A
        # ticket hash repeats whenever the same call is asked again, so each
        # asker is kept, not only the latest
        self._ticket_proposers: dict = {}
        # issue #1781: how many times each approval `requestId` has been spent
        # in this session. Every `approval-consumed` and `approval-emission`
        # record the session writes carries `use`, the 1-based index from here,
        # so `(requestId, use)` names one spend of a multi-use grant. Never reset
        # while the session lives, so an index never repeats for an id.
        self._spend_uses: dict = {}
        # roadmap 425 F3 / 427 F5: whether a CALLER-SUPPLIED resource valuation
        # may be written into the durable, cross-session approval WAL when a
        # crossing is approved. "withheld" (the DEFAULT) records it as UNRECORDED
        # — the resource-bearing-but-unrecorded shape `distill._project_resource`
        # already fails closed on. "bound" records it verbatim, which is what lets
        # a distilled rule name the target it crossed (item 251's N1).
        #
        # The default is `withheld` because the two mistakes are not symmetric.
        # Recording is IRREVERSIBLE and SILENT: the value lands in a cross-session
        # plaintext log on disk, it belongs to the caller rather than the operator
        # who said yes, and which values land there is decided by whether a
        # parameter happens to be NAMED `path`/`host`/`table`. Withholding is
        # neither: its only cost is that approvals whose target came from a caller
        # argument no longer fold into a distilled rule, the operator is TOLD when
        # that bites (`distill.Reason.RESOURCE_SCOPE_UNRECORDED` names this flag),
        # and `--approval-record-values bound` gets the fold back. Everywhere else
        # in this machinery the unset default is the fail-closed one; this is that
        # rule applied here. Author-written LITERAL targets are recorded under both
        # modes, so a composition that names its destinations in source pays
        # nothing. Set at serve time (`revl mcp serve --approval-record-values`);
        # see `_distillation_ledger_fields`.
        self.approval_record_values = "withheld"
        # the per-generation class map (item 246, Decision 2): rebuilt atomically
        # at every load/swap so a call decided against a stale map is impossible.
        # None when nothing is loaded or the policy is off.
        self._class_map = None
        # issue #1738: the agent-loop axes `state()` always reports. Cumulative
        # for the whole MCP session, so `_reset` leaves them alone, and a failed
        # load does not roll them back (`_SURVIVES_A_FAILED_LOAD`). The class map
        # they classify a call against when the policy is off is built lazily
        # per generation, `(generation, map)`.
        from .loop_axes import LoopAxes  # noqa: PLC0415
        self._loop_axes = LoopAxes()
        self._loop_class_map: tuple | None = None
        # the outstanding-ticket table (Fix 8): every class-(c) ticket the server
        # issues, keyed by its hash. `revl_approve` refuses a hash not in here —
        # an approval can only be minted for a question the server actually asked.
        # Replaced atomically with the class map at swap (a ticket from a previous
        # generation is gone, not stale).
        self._tickets: dict = {}
        # issue #1553: the NO an operator gave a pending single-party ticket
        # (`revoke_ticket`), keyed by its hash, until the re-issue it answers
        # consumes it (`_approval_decide_call`). One no refuses one re-issue, as
        # one yes fires one; asking again after that is a new question.
        self._ticket_refusals: dict = {}
        # the ANSWER ROUND each ticket is currently on, keyed by its hash. A
        # ticket hash is the deterministic identity of a QUESTION (component +
        # reach-closure candidate hash + kind + args digest), so the SAME
        # class-(c) crossing asked a second time — a repeated `esc.go`, an
        # activation gate re-run after a load that did not commit — carries the
        # SAME hash. The round is what separates "this question, asked again"
        # (a new yes is owed) from "the same answer, delivered twice" (an
        # idempotent no-op): it advances when the gate raises a ticket that has
        # no spendable approval standing behind it, and `approve_ticket` mints at
        # most one approval PER ROUND. See `_issue_ticket` / `approve_ticket`.
        # Lives and dies with `_ledger` — the rounds index it.
        self._ticket_rounds: dict = {}
        # issue #3216: ticket hash -> {raiser: round} for every identity whose
        # asking of it no yes has answered yet. A yes is minted for ONE of them
        # (`approve_ticket`'s `proposer`) and removes it, so another operator's
        # byte-identical call is its own question, never a spend of someone
        # else's approval. Replaced with the outstanding-ticket table.
        self._ticket_pending_raisers: dict = {}
        # the approval ledger (item 246, Decision 3): granted class-(c) approvals,
        # each bound to its ticket hash and the reach-closure candidate hash,
        # single-use. Persists across swaps (the candidate-hash check invalidates a
        # stale entry, so no revocation bookkeeping exists to forget).
        self._ledger: list = []
        # roadmap item 344 (fork b of the 246 open question 2 / 251 distillation
        # target, one item early): SESSION-SCOPED STANDING GRANTS an operator
        # mints once against a CAPABILITY (not one ticket hash) and per-call
        # class-(c) crossings consume against — decrementing `remainingUses`,
        # checked against `expiresAt` — instead of prompting single-use. Each
        # entry is keyed by (capability, reach-closure candidateHash, component,
        # session), so it takes the shell-escape shape (n repeat class-(c) calls
        # to the same capability, differing args) from n prompts to one mint.
        # Every Slice-1 invariant is preserved: hash-bound to the capability's
        # semantic identity, expiring (injectable clock, checked at the
        # crossing), single-session, and consumed durably via the same
        # consume-before-fire `approval-consumed` WAL. Persists across a swap
        # (the candidateHash check invalidates a stale grant, exactly as
        # `_ledger` does); reset per session (invariant 5).
        self._grants: list = []
        # item 442 (issue #2693): the lease providers, keyed by grant request id.
        # A delegatable handle carries no provider object (it is a value a
        # delegatee may read fields of), so the thing that can fire the host body
        # lives here and is resolved only after the grant has been checked and
        # spent. Per session, like the grant ledger.
        self._lease_providers: dict = {}
        # roadmap item 251 Slice 2: distilled `AutoApproveRule`s loaded from the
        # bound policy (`self.sandbox.auto_approve_rules`) into a persistent
        # standing-grant analog, matched by a component glob + realm + resource
        # scope + taint-subset gate rather than a frozen candidate hash. Unlike a
        # 344 grant (session-scoped, minted at runtime), these are POLICY: an
        # operator wrote them (or applied a distilled offer), so they persist and
        # are re-materialized each generation. `_auto_reviewed` persists the
        # enumerated glob-member set each rule was reviewed against (the H1 bind,
        # §6 A1): a component ENTERING the glob that was not in that set suspends
        # the rule, fail-closed. Keyed by the rule's canonical DSL so it survives a
        # swap's re-materialize. Reset per session.
        self._auto_rules: list = []
        self._auto_reviewed: dict = {}
        # item 334: the same review bind, taken over what each reviewed member IS
        # (`_component_signature`) and not only what it is called. The name-set
        # above cannot see a generation that puts different code behind a reviewed
        # name, which is exactly what an agent-authored successor does under
        # `Gate.propose` — it writes its own component names. Keyed, persisted and
        # reset on the same terms as `_auto_reviewed`, because it is the other
        # half of the same snapshot.
        self._auto_reviewed_sig: dict = {}
        # the rule's SPENT budget (`remainingUses`/`expiresAt`/`consumed`),
        # persisted on the same key and for the same reason as `_auto_reviewed`:
        # a rule is re-materialized each generation, and re-deriving the budget
        # from the rule text on each of those would RENEW it — silently turning
        # `uses N` into "N per generation" and resurrecting a rule whose `ttl` had
        # already lapsed. A 344 grant is immune by construction (its
        # `candidateHash` pin self-invalidates it on a swap); a 251 rule must
        # persist across swaps, so its budget has to persist with it. Reset per
        # session, exactly as the review bind is.
        self._auto_spend: dict = {}
        # the in-memory mirror of the `approval-granted` / `approval-denied`
        # records this session produced, WITH the item-251 shape-key fields, so
        # `distillation_offers` folds the live ledger without re-reading the WAL.
        self._approval_records: list = []
        # roadmap item 471: the MULTI-PARTY decision graph. One record per
        # (ticket hash, answer round) whose covering rule names approvers or
        # demands more than one of them, keyed by the round-scoped `requestId`
        # (the same unit `_ledger_entry_for_ticket` mints against, so the votes of
        # one round can never satisfy the next asking of the same question).
        # Each record holds the required set, the proposer, the votes cast so
        # far (authority-bound, one per operator) and the decision state. The
        # mirror of the `quorum-*` WAL records, so an in-process reader can audit
        # the graph without reopening the log. Reset per session (invariant 5).
        self._quorums: dict = {}
        # roadmap item 471 Slice 2: the ADMISSION receipts, keyed by the same
        # round-scoped `requestId`. One per spend of a multi-party decision's
        # authority, minted where the token is consumed rather than where the
        # votes closed the question (a satisfied quorum no crossing ever spent
        # authorized nothing). Derived from the `quorum-*` rows and the ledger
        # entry, never a second durable copy of them (`revl.mcp.quorum`).
        self._quorum_receipts: dict = {}
        # how many per-call class-(c) crossings auto-approved against a distilled
        # rule, and the offers/revokes applied this session (attribution + metrics).
        self._auto_consumed: int = 0
        self._distillation_seq: int = 0
        # how many per-call class-(c) crossings auto-approved against a standing
        # grant this session — the grant-consumed half of the metrics the 344
        # measurement reads beside prompts-per-session (Decision 6). Off-policy
        # this is never surfaced (`approval_metrics` returns None), so the
        # manifest and `state()` stay byte-identical.
        self._grants_consumed: int = 0
        # item 310 (capability-aware caching): the seam-method cache. The index
        # maps a provided (key, method) to its `cache` IR descriptor, rebuilt per
        # generation next to the class map. `_cache_entries` is the authority-
        # scoped entry store (keyed on the recorded grant + generation + args
        # digest); an entry lives only while its recorded grant, its generation,
        # its ttl, and its `invalidated_by` epochs all stand, so a hit can never
        # launder authority (the check fires on every access; a live hit only
        # skips the host body and the use consumption a miss performs). No ledger
        # (no policy) means no entry store: every access is a miss and the
        # capability/external declaration is dynamically inert (design
        # §enforcement, no-policy decision). `_cache_inval_epoch` bumps when a
        # crossing of a subscribed `invalidated_by` token fires, WAL-ordered so a
        # session never reads its own stale write. `cache pure` is memoized in the
        # emitted body and never reaches this store. All reset per generation.
        self._cache_index: dict = {}
        self._cache_entries: dict = {}
        self._cache_inval_epoch: dict = {}
        self._cache_inval_tokens: set = set()
        self._cache_hits: int = 0
        # `cache pure` memo table: keyed on (key, method, args digest), no
        # authority scope (the pure class crosses nothing, so it has no ledger
        # interaction by construction — it memoizes even in a no-policy session).
        # Generation-scoped like the entry store.
        self._cache_pure: dict = {}
        # item 246, Slice 2/3: granted typed `Approval[C]` entries (the language
        # surface, `await approval` / `with`). Distinct from `_ledger` (the
        # operator-layer ticket path): each carries a single `capability`, its
        # component, the reach-closure `candidateHash`, the `session`, an
        # `expiresAt` from the policy ttl, and the single-use `consumed` bit. The
        # runtime frame check (`Frame.approval_crossing`) reads these off the
        # SessionOwner, which the load below seeds from here.
        self._approval_grants: list = []
        # a stable identity for THIS session, bound onto every typed approval so a
        # token minted here is refused in a later session over the same workspace
        # and WAL (invariant 5, cross-session replay).
        import uuid  # noqa: PLC0415 — stdlib
        self._session_id = uuid.uuid4().hex
        # where the typed-approval WAL is written (item 246: recording makes the
        # consume-before-fire spend durable). The MCP session opens a WAL only for
        # a typed-approval composition; None picks a per-session temp path. Set by
        # the operator/test before load to control the location.
        self._wal_path: str | None = None
        self._clock_ms = None   # injectable ms clock (invariant 3); None = wall
        # roadmap 427 F8: the session clock is MONOTONIC-ANCHORED and RATCHETED.
        # `_clock_anchor` is the (wall_ms, monotonic_ns) pair `_now_ms` measures
        # elapsed time from, taken once on first read; `_clock_floor_ms` is the
        # high-water mark no later read may fall below. An expiry that a wall-clock
        # step backwards can un-expire is not an expiry. See `_now_ms`.
        self._clock_anchor: tuple[int, int] | None = None
        self._clock_floor_ms: int = 0
        # roadmap item 330: per-turn sources admitted THROUGH the in-language
        # crossing while a call is driving the loop, queued for wiring the moment
        # that call returns (a turn is never wired mid-call, exactly as the
        # self-evolution loop never swaps synchronously). Empty in every session
        # that does not admit, so nothing changes for one that does not.
        # Each entry is `(turn_doc, bundle)`, in admission order; a later turn
        # is decided against the composition widened by the ones before it.
        self._pending_admits: list[tuple[dict, dict]] = []
        # design 460 §4 (two-phase admission, Slice 2 — same-process half): the
        # applied set keyed by a turn's CONTENT decision key, so re-wiring the
        # identical turn plugs once and returns the recorded keys. This closes the
        # double-wire hazard `_drain_pending_admits` documents WITHOUT relying on
        # the queue being emptied first. Keyed by content (source digest, granted,
        # base manifest) and NOT by the durable `decisionId` — the durable id
        # carries the WAL seq for global uniqueness, but the in-process dedup must
        # catch the same turn wired twice regardless of where the WAL sits.
        # Process-local: a fresh process has an empty set and re-materializes the
        # turn through forward recovery (§5), never from this map.
        self._applied_decisions: dict[str, tuple] = {}
        # design 460 §4: the journal-served plug seam. When forward recovery
        # re-applies an ADVANCED decision (§5), it re-plugs the turn in
        # journal-served mode: at each fenced crossing the runtime asks
        # `serve_fenced_crossing`, and a crossing already recorded complete under
        # this decision is SERVED from the journal (returned, dispatched zero
        # times) instead of re-run — the whole point of §4, "no double-run of a
        # fenced extern" (§8). `_journal_served` maps a decision's fenced ordinals
        # to their recorded outcomes; the counters track the seam's position and
        # how many crossings actually dispatched (zero when everything was served,
        # the non-vacuity witness the §7 Slice-3 exit test asserts). Empty and
        # inert outside a re-apply, so a normal plug is untouched.
        self._journal_served: dict = {}
        self._journal_served_decision: str | None = None
        self._journal_served_ordinal = 0
        self._fenced_dispatch_count = 0
        # item 250 (session branching): once a session is FORKED, it is FROZEN —
        # retired at the fork step k, non-callable, so the shared rewound
        # workspace has exactly one live owner, the branch (Decision 4). `_frozen`
        # gates every op through `_require`; `_fork_at` names the step it was
        # frozen at, for the refusal message. A fresh session is never frozen.
        self._frozen = False
        self._fork_at: int | None = None
        # the pending fork enumeration (item 250, Decision 1): `fork` stores the
        # hash-bound rewound span here, and `fork_confirm` re-derives the hash and
        # refuses on any drift, exactly as the 245 commit binds its manifest hash.
        self._fork_pending: dict | None = None
        # item 443 (E-Stop): once an operator halts this session it is DEAD, not
        # paused. Every state-changing verb refuses (`_refuse_if_halted`);
        # `unload` and `estop_report` still work, and the way back is
        # `revl recover`, never a resume.
        self._halted = False
        # issue #3440: the wall-clock timer pump a served session runs while
        # loaded (None unless `start_wall_clock` armed it; stopped by `unload`)
        self._wall_pump = None
        # item 524 (awaitable teardown): the single retained close attempt. An
        # async host that closes from its own running loop cannot drive the
        # session's synchronous `_run` (`run_until_complete` refuses to nest a
        # second loop on the same thread), so `aclose` offloads the loop-bound
        # disposal to a worker thread and awaits it. This future IS that
        # in-flight attempt: a duplicate or post-cancellation caller joins it
        # rather than launching a competing teardown (Decision: one owned
        # teardown, never duplicated). None until the first `aclose`; kept
        # resolved after it settles so a later `aclose` reads the same result
        # (idempotent), and cleared by `load` when a fresh composition boots.
        self._teardown_future: asyncio.Future | None = None
        # item 628: the settled result of the retained attempt above, cached so
        # `teardown_disposition` can report the unresolved ownership WITHOUT
        # re-awaiting the future, and `rearm_teardown`/`strand_teardown` can read
        # what is still owed. None until an attempt settles; cleared with the
        # future by `load`, a re-arm, or a strand.
        self._teardown_settlement: dict | None = None
        # item 628 (residual): the unresolved settlement CARRIED FORWARD across
        # an explicit `rearm_teardown`, so re-arming a failed original-disposer
        # attempt does not lose the original identity or its prior failure/
        # unknown evidence. `teardown_disposition` reports it while a re-armed
        # attempt has not yet been re-driven, and the next attempt PRE-SEEDS its
        # ledger from it so the fresh settlement carries each original resource's
        # prior outcome. None until a re-arm carries one; cleared once the next
        # attempt settles, and by `load`/`_reset`.
        self._carried_unresolved: dict | None = None

    # -- plumbing ----------------------------------------------------------

    def _run(self, coro):
        loop = self._loop
        if loop is not None and asyncio._get_running_loop() is loop:
            # issue #3444: a sync drive from a callback or a body on this
            # loop's own thread cannot nest `run_until_complete`; refused by
            # name instead of asyncio's "already running"
            _close_unawaited(coro)
            raise _busy(self, "it is driven from inside its own running loop, "
                        "which is re-entry")
        turn = _SessionTurn(self)
        try:
            turn.__enter__()
        except SessionError:
            _close_unawaited(coro)   # refused before it ran: never awaited
            raise
        try:
            loop = self._loop_for_drive()
            if self._owner_thread is not None and loop.is_running():
                # issue #3444: another thread owns this loop (`run_owner_loop`),
                # so the drive is submitted to it and waited for here
                return self._drive_on_owner(coro)
            self._own_host_trace()
            return loop.run_until_complete(coro)
        finally:
            turn.__exit__(None, None, None)

    def _loop_for_drive(self) -> asyncio.AbstractEventLoop:
        if self._loop is None:
            # issue #3380: a new loop registers its self-pipe reader with a
            # copy of the current context, which here holds this session's
            # owner, and the owner reaches back to the session. Made under
            # an empty context, the loop holds no such reference, so a
            # session dropped while loaded can still be collected.
            # issue #3417: with `inline_loop`, the loop is an `InlineLoop`
            # that drives itself on the host's running loop instead.
            make = InlineLoop if self.inline_loop else asyncio.new_event_loop
            self._loop = contextvars.Context().run(make)
            # a session dropped while still loaded never reaches `_reset`;
            # close its loop when it is collected rather than leave that to
            # the loop's own finalizer and its ResourceWarning (issue #1720)
            weakref.finalize(self, _close_abandoned_loop, self._loop)
        return self._loop

    # -- the owner thread (issue #3444) -------------------------------------

    def run_owner_loop(self, then=None) -> None:
        """Idle this session's loop on the calling thread, which owns it until
        `stop_owner_loop` (issue #3444).

        `revl serve --http` calls this on the process main thread after the
        load, so activation and every call run on the same thread under every
        command: while it runs, a drive from any other thread (`call` from an
        HTTP handler, an operator verb from the listener) is submitted to this
        loop and waited for (`_drive_on_owner`), and a drive from this thread's
        own callbacks is refused as re-entry. One call at a time is the
        caller's lock (`http_guard.DispatchLock`), as before; the session turn
        (#3380) is taken per call by the thread that submits it and lent to
        this one for the drive, so the loop idles holding nothing between
        calls. `then` runs on the loop once it is running (the HTTP listener's
        start), so no request can arrive before the loop is."""
        if self._owner_thread is not None:
            raise _busy(self, "another thread already owns its loop")
        loop = self._loop_for_drive()
        if loop.is_running():
            raise _busy(self, "its loop is already running")
        # the idle is a drive of one future, not `run_forever`: a stop that
        # lands after this returns is then a no-op on a done future, where a
        # late `loop.stop()` would end the next `run_until_complete` early
        self._owner_thread = threading.get_ident()
        self._owner_stop = stop = loop.create_future()
        if then is not None:
            loop.call_soon(then)
        try:
            interrupt = loop.run_until_complete(stop)
        finally:
            self._owner_thread = None
            # a drive still pending (a body awaiting something) must not
            # resume inside the teardown's own drives, and its waiter must not
            # be left holding the turn: cancelled and run out here, on this
            # thread, so each releases its borrow and answers its waiter
            # before anything else drives the loop; cancelled here, before
            # the loop runs again, so a task whose first step is already
            # queued is cancelled at that step rather than started
            pending = dict(self._owner_tasks)
            for task in pending:
                task.cancel()
            loop.run_until_complete(self._settle_owner_tasks(pending))
            self._owner_stop = None
        if interrupt is not None:
            # a SIGTERM raised into a body's frame by `_owner_drive`: it ends
            # the serve as one raised at the idle wait does
            raise interrupt

    async def _settle_owner_tasks(self, pending: dict) -> None:
        """Wait for the cancelled drives still pending on the owner loop to
        finish, so each turn comes back and each waiter is answered. One loop
        turn runs even with nothing pending: a `submit` that landed as the
        owner left is refused there rather than left in the ready queue."""
        if pending:
            await asyncio.wait(pending, timeout=30)   # a body that eats its
        await asyncio.sleep(0)                         # cancel is not waited on
        for task, (coro, done) in pending.items():
            if task.done() and not done.done():
                # cancelled before its first step: `_owner_drive` never ran,
                # so its coroutine and its waiter are settled here
                _close_unawaited(coro)
                done.set_exception(SessionError(
                    f"{_turn_label(self)} did not finish its call: the served "
                    "session is shutting down (cancelled before it started, "
                    "issue #3444)", code="SESSION_BUSY"))
            if task.done():
                self._owner_tasks.pop(task, None)

    def stop_owner_loop(self) -> None:
        """Ask the owner thread to leave `run_owner_loop`, from any thread. A
        drive in flight finishes its current step first; a drive still pending
        is cancelled by the owner on its way out and its waiter answered with
        `SESSION_BUSY`. A no-op when nothing owns the loop."""
        self._end_owner_loop(None)

    def serve_concurrently(self) -> None:
        """Let several requests dispatch into this session at once (issue #3813).

        `revl serve --http` calls this (without an operator listener, which
        shares one dispatch lock with the face): the session's loop already
        idles on its owner thread (#3444) and asyncio runs any number of
        tasks on one loop, so a request thread submits its call and waits
        without taking the process-wide session turn exclusively, and
        handlers that await interleave. The turn still refuses a drive from
        the loop's own thread (re-entry), and every other session in the
        process still runs one at a time (#3380)."""
        self._concurrent_serve = True

    @property
    def concurrent_dispatch(self) -> bool:
        """Whether several requests may dispatch into this session at once
        (issue #3813): `serve_concurrently` was set and the loop is idling on
        its owner thread."""
        return self._concurrent_serve and self._owner_thread is not None

    def _end_owner_loop(self, interrupt) -> bool:
        stop, loop = self._owner_stop, self._loop
        if stop is None or loop is None or loop.is_closed():
            return False

        def end() -> None:
            if not stop.done():
                stop.set_result(interrupt)

        try:
            loop.call_soon_threadsafe(end)
        except RuntimeError:
            return False   # closed between the check and the call
        return True

    def _drive_on_owner(self, coro):
        """Run `coro` on the owner thread's loop and wait for it, under the
        session turn this thread holds (issue #3444).

        The turn is lent (`_lend_turn`) and the task borrows it with a copy of
        this thread's context, so the body sees the same context-local session
        owner `call` set here. The wait is bounded by the loop: when the owner
        thread leaves `run_owner_loop` with the drive still pending, the
        caller gets a refusal instead of waiting on a loop nobody runs."""
        loop = self._loop
        done: concurrent.futures.Future = concurrent.futures.Future()
        gave_up = None
        # issue #3813: under `serve_concurrently` the caller's `_run` took the
        # turn as nested (not exclusively), so there is nothing to lend: the
        # task runs on the owner loop under a copy of this thread's context,
        # like any concurrent drive
        concurrent_serve = self._concurrent_serve
        try:
            with (_lend_turn() if not concurrent_serve
                  else contextlib.nullcontext()):
                token = _TURN_LENT.get()
                if (not concurrent_serve
                        and (token is None or token is not _TURN_HOLDER["lend"])):
                    _close_unawaited(coro)
                    raise _busy(self, "its owner loop cannot borrow this "
                                "thread's session turn from inside another lend")
                context = contextvars.copy_context()

                def submit() -> None:
                    if done.cancelled():
                        _close_unawaited(coro)   # the caller gave up first
                        return
                    stop = self._owner_stop
                    if self._owner_thread is None or stop is None or stop.done():
                        # routed as the owner was leaving: the body is not
                        # started during the teardown
                        _close_unawaited(coro)
                        done.set_exception(_busy(
                            self, "its owner thread is leaving the loop, so the "
                            "call was not started (issue #3444)"))
                        return
                    # registered here, not at the task's first step: a task
                    # created in the iteration an interrupt ends has had none,
                    # and the owner's settle must still see it
                    task = loop.create_task(self._owner_drive(coro, done),
                                            context=context)
                    self._owner_tasks[task] = (coro, done)

                try:
                    loop.call_soon_threadsafe(submit)
                except RuntimeError as exc:
                    _close_unawaited(coro)
                    raise _busy(self, f"its owner loop is closed ({exc})") from exc
                grace = 5   # polls after the owner left, for the teardown's cancel
                while True:
                    try:
                        return done.result(timeout=0.2)
                    except concurrent.futures.TimeoutError:
                        if self._owner_stop is not None:
                            continue   # the owner idles, or settles on its way out
                        grace -= 1
                        if grace <= 0:
                            done.cancel()
                            gave_up = SessionError(
                                f"{_turn_label(self)} did not finish its call: "
                                "the owner thread left the session's loop while "
                                "it was pending (issue #3444)", code="SESSION_BUSY")
                            raise gave_up
        except SessionError as exc:
            if gave_up is not None and exc is not gave_up:
                # the lend's own complaint: its borrower, the pending task,
                # is still out there; the caller's answer is the give-up
                raise gave_up from exc
            raise

    async def _owner_drive(self, coro, done: concurrent.futures.Future) -> None:
        if done.cancelled():
            _close_unawaited(coro)
            return
        result = failure = None
        task = asyncio.current_task()
        try:
            with _SessionTurn(self):   # the lent turn, borrowed for the drive
                self._own_host_trace()
                result = await coro
        except Exception as exc:  # noqa: BLE001 - handed to the waiting thread
            failure = exc
        except BaseException as exc:
            # cancelled by `_close_loop`, or a SIGTERM raised into the body's
            # frame on the main thread: the waiter is told, and the interrupt
            # ends the owner's idle rather than sitting unretrieved on a task
            failure = SessionError(
                f"{_turn_label(self)} did not finish its call: the served "
                f"session is shutting down ({type(exc).__name__}, issue #3444)",
                code="SESSION_BUSY")
            if (isinstance(exc, asyncio.CancelledError)
                    or not self._end_owner_loop(exc)):
                raise
        finally:
            self._owner_tasks.pop(task, None)
            if not done.done():
                if failure is None:
                    done.set_result(result)
                else:
                    done.set_exception(failure)

    def _own_host_trace(self) -> None:
        """Route the host stubs' trace to THIS session's driver while it runs
        (issue #1859). The trace is one process-wide callback, and each driver
        installs its own at boot, so with two sessions loaded the later one
        would otherwise receive the earlier one's releases, and the earlier
        one's teardown would read its own released resources as unreleased."""
        driver = self._driver
        on_host = getattr(driver, "_on_host", None)
        if on_host is not None:
            driver.runtime.set_trace(on_host)

    def _close_loop(self) -> None:
        """Close the event loop a torn-down session ran on (issue #1720).

        An event loop holds descriptors (its selector and the self-pipe socket
        pair), and nothing closed this one: every Session that ever loaded kept
        three open for the life of the process. A long-running server that loads
        and unloads, and the test suite, grew by three per session. The next
        `load` opens a fresh loop through `_run`. Pending tasks are cancelled
        first: with nothing loaded there is nothing for them to finish, and a
        later `_run` would otherwise resume them against the next generation.
        A loop still running (a teardown offloaded to a thread that has not
        returned) is left alone; it is not ours to close yet."""
        loop = self._loop
        if loop is None or loop.is_closed() or loop.is_running():
            return
        pending = [task for task in asyncio.all_tasks(loop) if not task.done()]
        if asyncio._get_running_loop() is not None:
            # torn down from a coroutine on the HOST loop (`aclose`, `aabort`):
            # this thread cannot drive a second loop, so a loop with work
            # still pending is left to the finalizer, and an idle one closes
            if not pending:
                self._loop = None
                loop.close()
            return
        # issue #3380: the drain runs the session's tasks, so it takes the turn
        # like any other drive (a no-op inside `_reset` or `load`, which hold it)
        with _SessionTurn(self):
            self._loop = None
            try:
                for task in pending:
                    task.cancel()
                if pending:
                    loop.run_until_complete(
                        asyncio.gather(*pending, return_exceptions=True))
                loop.run_until_complete(loop.shutdown_asyncgens())
            finally:
                loop.close()

    @property
    def loaded(self) -> bool:
        return self._driver is not None

    @property
    def module(self):
        """Issue #3614: the emitted module of the composition currently loaded,
        for a host that must call a pure function of it by name (a rule written
        in revl that decides whether a run may start) without reading a private
        attribute.

        - None before `load`, after a `load` that failed, and after any
          teardown that resets the session (`unload`, `abort`, a resolved
          `aclose`).
        - After a live `swap` (so also `rollback` and `undo`) it is the module
          of the composition now running; a swap that was rejected and rolled
          back leaves the predecessor's composition (re-emitted after a
          teardown, so a new object, not the pre-swap one).
        - A completed `apply` replaces it with the module of the resulting
          composition; an `apply` that rolled back leaves it untouched.
        - Components an admitted turn adds are wired from a module of their own
          and are not part of this one: it keeps the module of the last whole
          composition loaded, swapped or applied.

        A read handle: call its pure functions and its case classes; do not
        mutate it. The session replaces the object on the next load or swap, so
        read the property again rather than caching the module across them."""
        return self._module

    def start_wall_clock(self) -> bool:
        """Issue #3440: drive the timer clock from the wall while this session
        is held served (`revl serve`). The pump is a daemon thread because a
        served session's loop runs only per request; a sync timer body fires
        on the pump thread, the same envelope a host thread already uses.
        Tests keep the virtual clock: nothing calls this but a serve entry
        point. Returns True when a pump was armed."""
        driver = self._driver
        pump_cls = getattr(getattr(driver, "runtime", None), "WallClockPump", None)
        if pump_cls is None:
            return False
        self.stop_wall_clock()
        self._wall_pump = pump_cls().start()
        return True

    def stop_wall_clock(self) -> None:
        pump = self._wall_pump
        if pump is not None:
            self._wall_pump = None
            pump.stop()

    def _require(self):
        if self._frozen:
            # item 250, Decision 4: a forked parent is retired at k and
            # non-callable — the branch is the only live continuation over the
            # shared rewound workspace. This is what makes "a second concurrent
            # fork" and any parent op after the fork a refusal, by construction.
            raise SessionError(
                f"session forked at step {self._fork_at}, frozen — a forked "
                "parent is retired at k and non-callable; the branch is the only "
                "live continuation over the shared workspace (item 250)")
        if self._driver is None:
            raise NothingLoaded("nothing is loaded — call revl_load first")
        return self._driver

    # -- lifecycle ---------------------------------------------------------

    @_one_turn
    def load(self, ir: dict, config: dict | None = None,
             record: bool = False, origin: dict | None = None, *,
             agent_authored: bool | None = None) -> dict:
        """Boot `ir` as this session's composition, or change nothing.

        A load that is refused, raises a ticket, or faults leaves the session
        exactly as it found it, apart from `_SURVIVES_A_FAILED_LOAD` (issue
        #1444). It used to leave the refused composition in place, so every
        later load failed with "a composition is already loaded" while the
        caller had been told its load failed.

        `agent_authored` is the authorship the caller's compile reported (the
        server passes its compile report's `authored`, as a forward swap
        does). None records it as unknown, which an undo to this generation
        reads as agent-authored (issue #3293)."""
        self._refuse_if_halted("load")   # item 443
        if self._driver is not None:
            raise SessionError("a composition is already loaded — swap or unload it")
        checkpoint = _LoadCheckpoint(self)
        try:
            state = self._boot(ir, config, record, origin)
        except BaseException as exc:
            checkpoint.restore(self)
            if checkpoint.had_no_loop and self._driver is None:
                # issue #1720: the failed load opened the loop; put that back
                # too, so a refused load leaves no descriptor behind either
                self._close_loop()
            _name_the_candidate(exc, ir)
            raise
        # issue #3293: the generation `_boot` just recorded says who wrote it
        if agent_authored is not None and self._history:
            self._history[-1]["agentAuthored"] = bool(agent_authored)
        return state

    def _boot(self, ir: dict, config: dict | None, record: bool,
              origin: dict | None) -> dict:
        """The body of `load`, which owns putting the session back if this
        raises."""
        # item 524: a fresh boot starts a fresh teardown lineage. Any resolved
        # close attempt from a previous composition on this same Session object
        # is stale; drop it so a later `aclose` tears down THIS composition
        # rather than replaying the old settlement.
        self._teardown_future = None
        self._teardown_settlement = None
        self._carried_unresolved = None
        # booting is admission: a draft with open obligations is checkable but
        # not runnable, and the refusal belongs here rather than in the Python
        # emitter's lap (docs/holes.md)
        open_holes = collect_holes(ir)
        if open_holes:
            raise SessionError(
                f"cannot load: {len(open_holes)} open typed hole(s) — "
                f"{summarize_holes(open_holes)}. A hole has a type and no "
                f"implementation, so it may never enter a running composition; "
                f"`revl_check` lists them (docs/holes.md)")
        ir = self._admit_host_config(ir, config)
        self._enforce_sandbox(ir)
        self._enforce_evidence(ir)
        # item 246, Slice 2: the policy-owned `requires approval` gate. A component
        # reaching an approval-required capability with no `with` edge is refused
        # at admission, before any runtime is touched (the same place the sandbox
        # refuses). Operator-owned — an author cannot waive it by omission.
        self._enforce_approval_admission(ir)
        # item 246: an enabled approval policy REQUIRES recording — without a WAL
        # there is no durable ticket spend and no answer to "which human decision
        # authorized this crossing"; a policy whose approvals evaporate is worse
        # than none. Refuse, don't degrade (Decision 2). A policy FILE that names
        # an approval-required capability enables the gate the same way as the
        # operator `--approval-policy` flag (Decision 3), so it too requires a WAL.
        policy_requires_approval = (
            self.sandbox is not None
            and getattr(self.sandbox, "requires_approval", None) is not None
            and self.sandbox.requires_approval())
        if (self.approval_policy is not None or policy_requires_approval
                or _ir_has_approval_edges(ir)) and not record:
            raise SessionError(
                "the approval policy requires recording — load with `record: "
                "true`. Without a WAL there is no durable approval spend and no "
                "audit join for a class-(c) crossing, so no in-memory approval "
                "mode ships (item 246, Decision 2, refuse-don't-degrade)")
        # item 246: the per-generation class map, and the activation gate over it,
        # BEFORE any runtime is touched — a candidate whose activation body reaches
        # a class-(c) emission does not boot without approval (Fix 1). Off when no
        # policy is configured, so nothing below runs and the load is byte-identical.
        self._class_map = self._build_class_map(ir)
        # design 460 §3: a class-map install moves the surface epoch. A fresh load
        # takes it from 0 to 1, alongside `_generation` below.
        self._surface_epoch += 1
        # item 251 Slice 2: materialize the bound policy's distilled auto-approve
        # rules against this generation, atomically with the class map so a call is
        # never decided against a stale rule set. Inert (empty) when the policy
        # names no `auto-approve` rule, so an off-distillation load is byte-identical.
        self._install_auto_approve_rules()
        # item 310: the seam-method cache index, rebuilt atomically with the class
        # map so a call is never decided against a stale cache contract. Surface H
        # runs first: the applicability fold over the PROVIDER closure, which only
        # a linked composition knows, refuses an uncacheable reach before boot.
        self._check_cache_applicability(ir, self._class_map)
        self._install_cache_index(ir)
        self._enforce_activation_gate(ir)
        # item 294 Slice 2: the capability-lease gate, alongside the activation
        # gate and BEFORE any runtime is touched. A `let l = effect lease …`
        # acquisition is class-(c)-gated and ticket-mediated: an ungated run
        # refuses it (no operator to consent), and a gated run raises ONE ticket
        # the operator mints the standing grant from — never a silent self-mint.
        self._enforce_lease_gate(ir)
        emit, runtime_mod, Context, FiberState = _backend()
        driver_class = _capturing_driver_class()
        self.config = config or {}
        self._driver = driver_class(ir, self.config, emit, runtime_mod, Context, FiberState)
        self.ir = ir
        self.origin = origin
        self.draft = None
        # roadmap item 330: bind this session as the live target of the classified
        # in-language `admit` crossing (stdlib/admit.rvl), so a composition that
        # `use`s it admits per-turn sources against THIS running session. Bound
        # here — before any activation body runs — so the crossing is live from
        # the first call. A no-op import cost for a composition that never admits.
        from . import admit_bridge as _admit_bridge  # noqa: PLC0415
        _admit_bridge.bind(self)
        # roadmap item 403: bind this session as the live target of the
        # un-privileged in-language `resolved_keys()` reflection query
        # (stdlib/reflect.rvl), so a composition that composes it reflects THIS
        # running session. A pure read — no frame, no approval — bound alongside
        # admit so both in-language seams see the same live session.
        from . import reflect_bridge as _reflect_bridge  # noqa: PLC0415
        _reflect_bridge.bind(self)
        self.recorder = replay_module().Recorder(ir) if record else None
        self._generation = 1
        # issue #2690: a fresh load is a fresh unit of work, so the attempt
        # count restarts even though the generation number does not.
        self._load_epoch += 1
        self._history = []  # #4826 research: _former_realms outlives the boot (why at _reset)
        # item 473: a fresh driver has recorded nothing and a fresh session has
        # sealed nothing, so the producer starts at the origin of both
        # populations. Armed here, before activation, because the load's own
        # `load` events are part of generation 1's trace.
        self._slo_cursor = 0
        self._slo_decisions = 0
        self._slo_last = None
        self._slo_paused = None
        self._slo_discover(origin)
        self._slo_arm_trace()
        # item 246, Decision 2 (F6): make the refusal above TRUE. It refuses a
        # policy load without recording because "without a WAL there is no
        # durable approval spend and no audit join" — but recording alone never
        # opened one: the only opener was `_configure_owner_approvals`, gated on
        # `_typed_approval_active`, so a composition with no typed-approval edge
        # and no `requires approval` rule ran the WHOLE ticket two-step against a
        # dict. `_consume_approval` and `_consume_grant` document
        # consume-before-fire as crash-safe BECAUSE the spend is durable, so open
        # the WAL for every policy-enabled session, here, before any activation
        # body can cross. `_ensure_wal_open` is idempotent, so the typed-approval
        # path below finds it open and is unchanged.
        if self.recorder is not None and (
                self.approval_policy is not None or policy_requires_approval
                or _ir_has_approval_edges(ir)):
            self._ensure_wal_open()
        # item 245: register the session commit-state owner before the
        # composition loads, so every activation frame joins its live-frame
        # registry (the commit verb's gate target). Installed through the shared
        # helper `swap` and `_abort_swap` also use, so no generation's load can
        # drift out of owner scope (the successor frames would otherwise capture a
        # cleared ambient owner and take the pre-245 implicit-commit path).
        self._install_session_owner(ir)
        booting = False
        try:
            module = self._prepare_module(
                ir, self._render_cached(self._driver, ir))
            # item 457: keep the emitted module so a caller that must rebuild
            # native ADT/Result case instances from the canonical wire encoding
            # (the HTTP face binding a typed `Request`) can reach the case
            # classes. A read-only handle; None until a composition is loaded.
            self._module = module
            booting = True
            self._run(self._driver._load(ir, module))
        except BaseException as exc:
            # item 372: a component's deferred activation did not complete —
            # "loaded" would be a lie. Tear the half-loaded composition down and
            # report not-loaded, surfacing the loud, named diagnostic instead of
            # leaving a fiber listed ACTIVE with no provision in ROOT. Issue
            # #1444: the same goes for any other fault once activation began,
            # and `load` puts the rest of the session back, so this no longer
            # `_reset`s (which also emptied state the load never owned).
            runtime_mod.clear_session_owner()
            if booting:
                try:
                    self._run(self._driver._dispose_all(ir))
                except Exception:  # noqa: BLE001 - best-effort teardown of a partial load
                    pass
            # a typed approval the partial generation spent stays spent: settle
            # it onto the session's record before its owner is dropped.
            self._settle_approval_spend(self._owner)
            if isinstance(exc, _activation_error()):
                raise SessionError(str(exc)) from exc
            raise
        finally:
            # frames are built during load; stop capturing so a later, unrelated
            # Frame (a bare test) does not join this session's registry.
            runtime_mod.clear_session_owner()
        self._record_generation()
        return self.state(drain=True) | ({"recording": True} if record else {})

    def _typed_approval_active(self, ir: dict) -> bool:
        """Whether the typed-approval frame check enforces for this composition
        (item 246, Slice 3). True when the program uses the `with a` surface, when
        an extern declared `requires approval`, or when the bound boundary policy
        names an approval-required capability. False = the frame check is a
        passthrough and load is byte-identical."""
        if self.sandbox is not None and getattr(self.sandbox,
                                                "requires_approval", None) \
                and self.sandbox.requires_approval():
            return True
        for ext in ir.get("externs") or []:
            if ext.get("requires_approval"):
                return True
        return _ir_has_approval_edges(ir)

    def _approval_candidate_hashes(self, ir: dict) -> dict:
        """Per-component reach-closure candidate hash for the runtime frame check
        (invariant 4). Reuses the Slice-1 `ClassMap.candidate_hash` over each
        component's activation reach closure; a swap that changes any semantic
        entry in the closure changes the hash, invalidating standing tokens."""
        from .approval import ClassMap  # noqa: PLC0415 — lazy, no cordis
        cm = ClassMap(ir)
        out: dict = {}
        for comp in ir.get("components") or []:
            name = comp["name"]
            sid = f"{name}:activation"
            reach = cm._reach.get(sid)
            closure = (reach["closureComponents"] if reach is not None
                       else {name})
            out[name] = cm.candidate_hash(closure)
        return out

    def _settle_approval_spend(self, prev) -> None:
        """Carry a spent `Approval[C]` back onto the session's own record (item
        246, Decision 3).

        `SessionOwner.grant_approval` stores a COPY of each grant and the frame
        check spends that copy (`SessionOwner.consume_approval`), so a crossing
        left the session's `_approval_grants` entry reading `consumed: False`.
        Seeding the next generation's owner from an unspent-looking entry
        therefore re-armed a token that had already been spent: a single-use
        approval fired again on `unload`/`load`, on `swap` and on `rollback` —
        each one an irreversible class-(c) crossing the operator approved
        exactly once. The generation boundary is the only place the two records
        meet, so it is where the spend is settled.

        An entry only ever moves from unspent to spent, so this narrows what a
        crossing may do and can never widen it."""
        if prev is None or not self._approval_grants:
            return
        spent = {e.get("requestId")
                 for e in getattr(prev, "approval_ledger", None) or []
                 if e.get("consumed")}
        if not spent:
            return
        for grant in self._approval_grants:
            if grant.get("requestId") in spent:
                grant["consumed"] = True

    def _install_session_owner(self, ir: dict) -> None:
        """Create a FRESH session commit-state owner for the generation about to
        load, seed its typed-approval state, and make it the process-global owner
        (item 245) BEFORE any activation Frame is built.

        Every path that loads a generation — `load`, `swap`'s successor, and
        `_abort_swap`'s reloaded predecessor — installs the owner this way, so the
        generation's frames all capture a live `_SESSION_OWNER` at `Frame.__init__`
        and join its live-frame registry (the commit/abort gate target). Without
        it, a successor generation's frames capture a cleared ambient owner (None),
        never `register_frame`, and take the pre-245 implicit-commit path at
        teardown — so a later session abort restores nothing. One owner per
        generation matches `load` (each `load` builds a fresh owner) and the swap
        lifecycle (the previous generation's frames were disposed at `swap`'s
        `_dispose_all` before the successor loads). The caller guarantees
        `clear_session_owner()` in a finally that covers the load."""
        runtime_mod = self._driver.runtime
        prev = self._owner
        # through `_approval_wal`, so the owner sees an OPEN log or none — a
        # closed one must never be written into from inside a crossing.
        self._owner = runtime_mod.SessionOwner(wal_getter=self._approval_wal)
        # item 247 second-pass (F2, data loss): a hot-swap disposes the
        # PREDECESSOR generation (`swap`/`_abort_swap` run `_dispose_all` just
        # above) while the predecessor owner's verdict is still pending, so those
        # frames ESCROW their undischarged transactional/compensation entries
        # into `prev` (`Frame.drain`'s mid-session-withdrawal branch). Installing
        # a fresh owner for the successor generation must CARRY THAT ESCROW OVER,
        # or the pre-swap witnessed mutations are orphaned in the dead owner: a
        # later `Session.abort()` reverts nothing (`begin_abort`/`finalize_abort`
        # iterate the NEW owner's escrow) and a commit never discharges their WAL
        # descriptors (`_witnessed_seqs` reads the new owner), so `revl recover`
        # would roll back committed work. Transfer the escrow and the session-
        # cumulative residue/prompt bookkeeping onto the successor; the per-
        # generation approval state is re-seeded fresh below (the reach-closure
        # candidate hashes change per generation, so a stale ledger must NOT
        # carry over). `load` sees `prev is None` (a fresh session), so this is
        # inert there — only a swap/abort-swap has a predecessor to inherit from.
        if prev is not None:
            self._owner._escrow = prev._escrow
            # item 245 Decision 3: the deferral queue is owned by the driver
            # ("the same owner as the escrow"), not by any frame, so its entries
            # survive the withdrawal of the activation that enqueued them. The
            # successor generation's fresh owner starts with an EMPTY queue, so
            # without this carry a pending class-(b) emission is orphaned in the
            # dead owner: it never flushes, `commit_confirm` reports
            # `noResidue: True` over an empty manifest, and `revl recover` reads
            # the activation-complete short-circuit as balanced. Move, never
            # copy — a stale owner must not be able to report the entries again.
            self._owner._queue = prev._queue
            prev._queue = []
            self._owner.compensation_residue = prev.compensation_residue
            self._owner.prompts = prev.prompts
            self._owner.flush_residue = prev.flush_residue
            self._owner.approvals = prev.approvals
            # …and settle any typed approval the predecessor generation already
            # spent, BEFORE the seeding below can hand it to the successor as an
            # unspent token (a single-use approval must not re-arm across a
            # generation boundary).
            self._settle_approval_spend(prev)
        # item 246, Slice 3: seed the SessionOwner with the typed-approval state
        # BEFORE the activation body runs, so a `with a` crossing in the activation
        # body checks and consumes its token against the live ledger (the runtime
        # frame check). No-op unless the program uses the surface, so a session
        # without typed approvals is byte-identical.
        self._configure_owner_approvals(ir)
        # item 294 Slice 2: the lease acquire/revoke bridge. Inert unless the
        # program acquires a lease; the acquisition resolves the grant the lease
        # gate already minted, and its disposer's own-requestId revoke rides here.
        self._owner.lease_acquire = self._runtime_lease_acquire
        self._owner.lease_revoke = self._runtime_lease_revoke
        # item 442 (issue #2693): the delegated-crossing seam. The provider is
        # resolved by request id from this session's registry; the crossing is
        # decided and spent by the ordinary class-(c) machinery, attributed to
        # the receiving component, and paired to its emission record after the
        # provider fires. Inert unless a composition mints and hands out a
        # delegation.
        self._owner.delegate_begin = self.delegate_begin
        self._owner.delegate_fired = self.delegate_fired
        self._owner.lease_provider = self.lease_provider
        runtime_mod.set_session_owner(self._owner)

    def _configure_owner_approvals(self, ir: dict) -> None:
        """Push the session's typed-approval state onto the SessionOwner so the
        runtime frame check can enforce it (item 246, Slice 3)."""
        owner = self._owner
        if owner is None or not self._typed_approval_active(ir):
            return
        owner.approval_enforced = True
        owner.session_id = self._session_id
        owner.approval_candidates = self._approval_candidate_hashes(ir)
        owner.now_ms = self._now_ms   # the same injectable clock (invariant 3)
        for grant in self._approval_grants:
            owner.grant_approval(grant)
        # item 246, Decision 3: make the consume-before-fire spend durable. The
        # MCP session otherwise leaves the WAL closed (only `revl run --wal`
        # opens it); a typed-approval composition needs it open BEFORE the
        # activation body's crossing, so the `approval-consumed`/`approval-emission`
        # pair is written and the audit can join them on `requestId`.
        #
        # item 413 rides in `_ensure_wal_open`: the approval WAL defaults into a
        # durable, owner-only per-user state directory, not the reboot-wiped/
        # world-traversable tempdir. "The gate's authority is the WAL" — it must
        # outlive a reboot and stay unreadable to other local accounts. Idempotent,
        # so a policy session whose log `load` already opened is untouched.
        self._ensure_wal_open()

    def grant_language_approval(self, capability: str, component: str,
                                fields: dict | None = None,
                                ttl_ms: int | None = None,
                                candidate_hash: str | None = None) -> dict:
        """Mint a typed `Approval[C]` grant — the language-surface analogue of
        `approve_ticket` (item 246, Decision 3). Binds the capability, the
        component, the live reach-closure candidate hash, the session, and an
        `expiresAt` from the policy ttl (or the rule's default). Single-use; the
        runtime frame check consumes it at the crossing. A `approval-granted` WAL
        record makes it durable."""
        candidate = candidate_hash
        if candidate is None and self._class_map is not None:
            candidate = self._class_map.candidate_hash({component})
        elif candidate is None and self._owner is not None:
            candidate = self._owner.approval_candidates.get(component)
        rule = (self.sandbox.approval_rule_for(capability)
                if self.sandbox is not None
                and getattr(self.sandbox, "approval_rule_for", None) else None)
        if ttl_ms is None and rule is not None:
            ttl_ms = rule.ttl_ms
        now = self._now_ms()
        request_id = "appr:" + str(len(self._approval_grants) + 1) + ":" + capability
        entry = {
            "requestId": request_id,
            "capability": capability,
            "component": component,
            "candidateHash": candidate,
            "session": self._session_id,
            "fields": dict(fields or {}),
            "grantedAt": now,
            "expiresAt": (now + ttl_ms) if ttl_ms is not None else None,
            "consumed": False,
        }
        self._approval_grants.append(entry)
        if self._owner is not None:
            self._owner.grant_approval(entry)
            wal = self._approval_wal()
            if wal is not None:
                wal.record_approval_granted({
                    "requestId": request_id, "capability": capability,
                    "component": component, "candidateHash": candidate,
                    "session": self._session_id, "fields": entry["fields"]})
        return dict(entry)

    def _enforce_approval_admission(self, ir: dict) -> None:
        """item 246, Slice 2: refuse admission for a component reaching a
        policy-approval-required capability with no covering `with` edge. Set
        operations over the audit graph, so nothing boots on a breach (the same
        no-runtime admission the sandbox uses). No-op unless the bound policy
        names an approval-required capability."""
        if self.sandbox is None \
                or getattr(self.sandbox, "approval_rules", None) in (None, ()):
            return
        from ..policy import approval_admission, first_error  # noqa: PLC0415
        error = first_error(approval_admission(self.sandbox, ir))
        if error is not None:
            raise SessionError(str(error).split("\n")[0])

    def _admit_host_config(self, ir: dict, config: dict | None) -> dict:
        """`ir` with the host's config table checked and folded in. Recovery
        replaces it: it boots with the table the crashed run booted with."""
        self._enforce_environment_contract(ir, config)
        # issue #3484: a host table for a row's component is a value change to
        # that row (426 §3.1 level 3), typed and recorded in the rows IR, so
        # what the manifest and the audit report is what runs
        return _configure_rows_from_host(ir, config)

    def _enforce_environment_contract(self, ir: dict, config: dict | None) -> None:
        """Item 350: the `boot` component's environment contract, checked at the
        MCP load seam the same way `revl run --env` checks it at the CLI seam.

        `revl_load` has a SINGLE config channel, so unlike the CLI there is no
        `--env`/`--config` split to enforce here: a boot component's entry in the
        supplied config map IS the environment injection. What is enforced is
        everything that is a property of the value rather than of the channel —
        an undeclared key, a value of the wrong declared type, and a value
        outside its declared `under`/`in` bound. Without this the MCP surface
        would be a way to inject past the bounds the CLI enforces, which is
        exactly the silent widening the contract exists to remove.

        Inert for a composition with no boot component, so an ordinary load is
        byte-identical. The refusal names the field and the author-written bound
        and NEVER the value: a contract field may be a credential, and a session
        refusal travels back over the wire."""
        from ..run import _boot_component, _contract_violations  # noqa: PLC0415

        boot = _boot_component(ir)
        if boot is None:
            return
        supplied = (config or {}).get(boot["name"]) or {}
        problems = _contract_violations(boot, supplied)
        if problems:
            rendered = "; ".join(problems)
            raise SessionError(
                f"cannot load: {rendered}. `boot component {boot['name']}` is "
                "this composition's environment contract — the exhaustive, typed "
                "list of what the host must inject (item 350)")

    def _enforce_sandbox(self, ir: dict) -> None:
        """The agent-sandbox invariant (roadmap item 33). When a `sandbox`
        policy is set, every component being admitted here is agent output:
        its G8 reach must stay within the policy's `mcp` allow-list. A breach
        refuses admission before any runtime is touched — the sandbox profile
        is a machine-checked gate, not a review convention.

        Deliberately additive and self-contained: no runtime is needed to
        decide it (it is set operations over the audit graph), so a draft that
        over-reaches is refused without the composition ever booting."""
        if self.sandbox is None or self.sandbox.mcp_allow is None:
            return
        from ..audit_diff import audit_report  # noqa: PLC0415 — lazy, no cordis
        from ..policy import evaluate  # noqa: PLC0415

        audit = audit_report(ir)
        everyone = frozenset(audit.get("boundary") or {})
        violations = evaluate(self.sandbox, audit, mcp_components=everyone)
        if violations:
            detail = "; ".join(v.message.split(" — ")[0] for v in violations)
            raise SessionError(
                f"agent-sandbox refuses admission: {detail}. The sandbox "
                f"permits [{', '.join(self.sandbox.mcp_allow)}] and nothing "
                f"else (boundary policy, docs/boundary-policy.md)")

    def record_gauntlet(self, dossier: dict) -> None:
        """Store an admissible gauntlet dossier under each component it graded
        (item 290, §4), so a later `mcp requires evidence [gauntlet admissible]`
        admission can read the operator-run session dossier.

        The key is the graded component's ``(name, digest)`` — the program that
        was actually graded, not the name it happened to carry. A dossier whose
        components carry no digest records nothing: an unbound dossier cannot
        be evidence, so it is refused rather than trusted (fail-closed)."""
        if not isinstance(dossier, dict) or dossier.get("verdict") != "admissible":
            return
        for comp in (dossier.get("candidate") or {}).get("components") or []:
            name = comp.get("name")
            digest = comp.get("digest")
            if name and digest:
                self._gauntlet_dossiers[(name, digest)] = dossier

    def _enforce_evidence(self, ir: dict) -> None:
        """item 290, §4: the confidence/evidence admission rules over agent
        output. When the sandbox policy carries `requires evidence` rules, every
        MCP-admitted component must clear its thresholds. The live session
        gauntlet dossier (operator-run, no attestation root) is plumbed in for
        components it graded; every other facet stays `unavailable` for a draft,
        so a rule thresholding published evidence refuses fail-closed.

        The dossier is looked up by the admitted component's CONTENT digest, not
        its name: the evidence says "this program was graded", and a component
        that merely shares a name with a graded one is a different program that
        has not been graded at all.

        Additive: a no-op unless the bound sandbox names evidence rules, so an
        evidence-free sandbox admits exactly as before."""
        if self.sandbox is None \
                or not getattr(self.sandbox, "evidence_rules", ()):
            return
        from ..audit_diff import audit_report  # noqa: PLC0415 — lazy, no cordis
        from ..policy import evaluate, first_error  # noqa: PLC0415
        from .. import registry as reg  # noqa: PLC0415
        from .gauntlet import component_digest  # noqa: PLC0415 — gauntlet imports session

        audit = audit_report(ir)
        everyone = frozenset(audit.get("boundary") or {})
        bodies = {c.get("name"): c for c in ir.get("components") or []}
        evidence = {}
        for name in everyone:
            body = bodies.get(name)
            if body is None:
                continue
            dossier = self._gauntlet_dossiers.get((name, component_digest(body)))
            if dossier is not None:
                evidence[name] = reg.EvidenceBundle(gauntlet=dossier)
        error = first_error(evaluate(self.sandbox, audit,
                                     mcp_components=everyone, evidence=evidence))
        if error is not None:
            raise SessionError(str(error).split("\n")[0])

    def _emit_or_refuse(self, driver, ir: dict,
                        source: str | None = None, code=None):
        """`driver._emit_module(ir)`, with the py tier's REFUSAL turned into a
        `SessionError` (issue #1406).

        The emitter refuses a document it cannot lower rather than silently
        emitting less than it was given. That refusal is an ANSWER, and the MCP
        transport classifies an answer by the exception type it arrives as: a
        `SessionError` becomes `category: "session"`, while anything else falls
        through to the generic handler and becomes `category: "internal"`. So a
        named tier limit was advertised over the wire as an internal revl fault,
        and an agent branching on `category` was told to file a bug rather than
        change the document. In-process (`Session.load` called directly, as the
        embedding tests and `truc` do) it was worse: a raw 16-frame traceback.

        `refusals(driver.emit)` is that emitter module's own `EmitError` and
        nothing wider. An emitter FAULT stays uncaught and still reaches the
        transport's generic handler, which is where a compiler bug belongs.

        `source`, when given, is `ir` already rendered by `_render_or_refuse`,
        and `code`, when given, that text compiled by an earlier generation.
        """
        rendered = {} if source is None else {"source": source}
        if code is not None:
            rendered["code"] = code
        try:
            return driver._emit_module(ir, **rendered)
        except refusals(driver.emit) as refusal:
            raise _emitter_refused(refusal) from refusal

    def _render_or_refuse(self, driver, ir: dict) -> str:
        """Render `ir` with the py emitter and nothing else, with the same
        refusal mapping as `_emit_or_refuse`.

        Rendering is where every emitter refusal is raised, and it does not
        touch the running generation: no generation number, no trace reset, no
        module registered or executed. That is what lets `swap` run it BEFORE it tears the running generation
        down, so a refused successor leaves that generation serving (issue
        #1446)."""
        try:
            return driver.emit.emit(ir)
        except refusals(driver.emit) as refusal:
            raise _emitter_refused(refusal) from refusal

    def _render_cached(self, driver, ir: dict) -> _Rendered:
        """`ir` rendered, from the session's render cache when it holds this
        document (issue #3383), else by `_render_or_refuse`. A hit also carries
        the code object, so the generation that runs it skips the compile too.
        Nothing here touches the running generation, so a swap still runs it
        before the teardown."""
        key = _RenderCache.key(driver.emit, ir)
        held = self._renders.get(key)
        if held is not None:
            source, code, offered = held
            return _Rendered(source=source, code=code, key=key,
                             offered=offered)
        return _Rendered(source=self._render_or_refuse(driver, ir), key=key)

    def export_render(self, ir: dict) -> dict | None:
        """The render this session holds of `ir`, as a JSON-safe bundle another
        process can hand to its own session's `offer_render` (issue #3423), or
        None when this session never rendered `ir` or `ir` has no key.

        It carries the module text, the compiled code as base64'd marshal
        bytes, the hex digests of the document and the emitter (the render
        cache key's two), and the sha256 the taking generation records.

        Host-only: no MCP tool and no HTTP route reaches this method. The
        bundle is code, so the host must carry it over a channel nobody else
        can write to; its digests are not a signature."""
        key = _RenderCache.key(_backend()[0], ir)
        held = self._renders.get(key)
        if held is None:
            return None
        source, code, _offered = held
        return {
            "source": source,
            "code": base64.b64encode(marshal.dumps(code)).decode("ascii"),
            "emitter": key[1].hex(), "document": key[0].hex(),
            "renderOffered": hashlib.sha256(source.encode("utf-8")).hexdigest(),
        }

    def offer_render(self, ir: dict, source: str, code=None, *,
                     emitter: str | None = None,
                     document: str | None = None) -> dict:
        """Hand this session the text (and code) a host already built for `ir`,
        so the next load or swap of that document skips the render (and, with
        `code`, the compile too) (issue #3597).

        The pair is kept under the key `_render_cached` reads: the document's
        digest plus THIS session's own emitter, so a pair offered for another
        document, or read by a session with another emitter, is never used.
        Nothing else changes: every admission gate still runs on the load or
        swap that picks it up, and each generation still gets its own module.
        `code`, when None, is `source` compiled here; a source that does not
        compile is refused and nothing is kept. `code` may also be the marshal
        bytes `export_render` carries (decoded from its base64); bytes that do
        not decode to a code object are refused and nothing is kept.

        `emitter` and `document` are the hex digests `export_render` names
        (issue #3423). One that is given must be this process's own emitter's,
        or that of `ir`, or the offer is refused before `code` is decoded and
        nothing is kept. One left None is vouched for by the host, as in an
        in-process hand-over.

        Host-only: no MCP tool and no HTTP route reaches this method. `code`
        is executed by the load or swap that picks it up, and marshal is not
        safe on hostile bytes, so a caller must only offer a render it trusts:
        whoever can write the bundle can write its digests. The host vouches
        that `source` is what the py emitter renders for `ir`, and `code` what
        `source` compiles to. Neither is checked: code of another text is run
        while the history records `source`.

        The generation that runs it records `renderOffered`, the sha256 of
        `source`, in its history entry. Returns that digest and whether `ir`
        had a key (a document that cannot be keyed is not kept)."""
        try:
            digest = hashlib.sha256(str.encode(source, "utf-8")).hexdigest()
        except (TypeError, UnicodeEncodeError) as exc:
            raise SessionError("offer_render: `source` must be the module text "
                               f"({exc})") from exc
        emit = _backend()[0]
        key = _RenderCache.key(emit, ir)
        if emitter is not None and emitter != _emitter_digest(
                emit, getattr(emit, "emit", None)).hex():
            raise SessionError("offer_render: the render was made by another "
                               "emitter than this process's own")
        if document is not None and (key is None or document != key[0].hex()):
            raise SessionError("offer_render: the render was made of another "
                               "document than `ir`")
        if code is not None:
            if isinstance(code, (bytes, bytearray)):
                try:
                    code = marshal.loads(code)
                except (ValueError, EOFError, TypeError, SystemError) as exc:
                    raise SessionError("offer_render: `code` is not marshalled "
                                       f"code ({exc})") from exc
            if not isinstance(code, types.CodeType):
                raise SessionError("offer_render: `code` must be a code object")
        if code is None:
            try:
                code = compile(source, "<revl-run offered>", "exec")
            except (SyntaxError, ValueError) as exc:
                raise SessionError(
                    f"offer_render: the offered source does not compile "
                    f"({exc})") from exc
        self._renders.put(key, source, code, digest)
        return {"renderOffered": digest, "kept": key is not None}

    def _prepare_module(self, ir: dict, rendered: _Rendered | None = None):
        """Emit the module and, when recording, instrument it before load.

        Instrumentation has to happen between emit and `plugin`, because it
        replaces each component's `apply` — the fiber's context chain is fixed
        at plugin time and there is no way in afterwards.

        `rendered` is `ir` already rendered (`_render_cached`), from a load, or
        from a swap that rendered it before teardown. Its text and the code
        this generation compiled from it are then kept for the next load or
        swap onto the same document.
        """
        driver = self._driver
        if rendered is None:
            module = self._emit_or_refuse(driver, ir)
        else:
            module = self._emit_or_refuse(driver, ir, rendered.source,
                                          rendered.code)
            self._renders.put(rendered.key, rendered.source,
                              getattr(driver, "emitted_code", None),
                              rendered.offered)
        # issue #3597: the generation `_record_generation` records next ran a
        # text the host offered, or did not (every call settles it afresh)
        self._render_offered = None if rendered is None else rendered.offered
        if self.recorder is not None:
            filename, source = driver.emitted
            self.recorder.register_source(filename, source)
            self.recorder.activation_origin()
            self.recorder.timelines.clear()
            self.recorder.instrument(module, ir)
        return module

    def swap(self, ir: dict, origin: dict | None = None,
             migrate: str = "generational", *, agent_authored: bool) -> dict:
        """Replace the running composition. The caller has already had the
        candidate admitted; this performs the transition.

        When a swapped *template* has live instances (spawned children of some
        component — docs/design-v2-instances.md), their **state migrates** onto
        the successor template (roadmap item 10, "hot-swap with live
        instances"). `migrate` selects the reconciliation policy:

        * ``"generational"`` (default) — capture each live instance's state
          before teardown, then re-seat it onto the successor's freshly-spawned
          instances, gated by a **state-compatibility** check. An incompatible
          successor (one that drops or retypes an instance's state, or is gone)
          is *rejected*: the whole swap rolls back with the original state
          intact, rather than silently dropping it (Q3/Q4).
        * ``"respawn"`` — today's teardown semantics: instances die with the
          old composition and the successor starts them cold. No migration, and
          (F4) NO provider hand-off capture either — a cold start carries nothing
          across, so a rollback through `respawn` cannot launder the generation
          it rolls back FROM into the one it rolls back TO.
        * ``"handoff_back"``, an undo's policy (issue #3293). The instance
          layer starts cold as under ``"respawn"``, but a provider's live state
          crosses BACK across a `handoff` both generations declare on the same
          key when the restored generation's shape accepts the running state
          (the restore direction of the same §5 relation). A key either side
          does not declare, or one whose shapes disagree in that direction,
          starts cold exactly as before, and the undo dossier says so.
        * ``"declared"`` — the item-334 disclosure policy `Gate.propose` uses for
          an AGENT-authored successor. Operator (gen N) state crosses the trust
          boundary onto the untrusted successor ONLY through a `handoff` declared
          AND §5-type-compatible on BOTH sides (the item-53 accept-vs-export gate,
          run here because propose's standalone compile never threaded the running
          manifest). The undeclared/untyped item-10 instance channel is NOT
          crossed: a live instance whose template the successor CHANGES refuses
          BEFORE teardown with STATE_UNDISCLOSED, gen N untouched, rather than
          being silently migrated by candidate-written template name + host class
          alone. A template the successor re-declares with the same code is the
          operator's own and is not a crossing (#2423 follow-up); its live
          instance state is captured and re-seated exactly as under
          ``"generational"`` (issue #2673), so the admitted edit does not leave
          the instance cold.
          The same gate runs for ANY `agent_authored` successor, whatever
          `migrate` says (issue #2423); `declared` is how `Gate.propose` selects
          it.

        Composition-level (static) state is unaffected either way; this only
        reconciles the dynamic instance layer the static swap never saw.

        A swap that does not succeed leaves the running composition serving
        (issue #1446). Everything that can refuse the successor runs before the
        teardown, in `_plan_swap`: the gates, and rendering the successor, which
        is where an emitter refusal is raised. A refusal or fault there puts the
        whole session back from a checkpoint, exactly as a failed `load` does
        (`_LoadCheckpoint`, with the same `_SURVIVES_A_FAILED_LOAD`), and the
        running generation was never touched. Past the teardown the running
        generation is gone, so `_cut_over` rolls back ANY failure by rebooting
        it (`_abort_swap`), not only a failed activation."""
        driver = self._require()
        self._refuse_if_halted("swap")   # item 443
        checkpoint = _LoadCheckpoint(self)
        try:
            ir = _configure_rows_from_host(ir, self.config)
            plan = self._plan_swap(driver, ir, migrate, agent_authored)
        except BaseException as exc:
            checkpoint.restore(self)
            _name_the_candidate(exc, ir)
            raise
        try:
            said = self._cut_over(driver, ir, origin, plan)
        except ApprovalRequired as exc:
            _name_the_candidate(exc, ir)
            raise
        # Issue #3381: the frames disposed at this swap may have left
        # `NotReversed` records (an `undo` that did not put a key back). The
        # answer names them, in `unload`'s `compensationResidue` shape, and
        # the driver's list is drained: a reported record is not kept, and one
        # that no answer read is what `unload` reports.
        said["compensationResidue"] = _drain_driver_residue(driver)
        return said

    def _enforce_served_surface(self, ir: dict) -> None:
        """Issue #3430: refuse a successor the serving face cannot follow."""
        check = self.served_surface_check
        problem = check(ir) if check is not None else None
        if problem is not None:
            raise SessionError(problem, code="SERVED_SURFACE_CHANGED")

    def _plan_swap(self, driver, ir: dict, migrate: str,
                   agent_authored: bool) -> "_SwapPlan":
        """Everything `swap` does before the teardown: every gate, rendering
        the successor, and capturing the state that crosses. The running
        generation is still live and serving throughout, and nothing here may
        change it, so a raise from here leaves it exactly as it was."""
        self._enforce_served_surface(ir)
        self._enforce_sandbox(ir)
        self._enforce_evidence(ir)
        # item 246: classify the candidate and gate its activation reach BEFORE
        # any teardown — a swap-in whose activation body reaches a class-(c)
        # emission answers for it with the ticket two-step before it boots, which
        # is the bypass Fix 1 exists to keep shut (an emission moved from a
        # provide-method into the activation body must not dodge the prompt). The
        # new map replaces the live one atomically only once the swap completes,
        # so a call mid-swap is impossible.
        new_map = self._build_class_map(ir)
        self._enforce_activation_gate(ir, class_map=new_map)
        # item 310, surface H: the successor's cache declarations are folded over
        # the SUCCESSOR's provider closure, here — before any teardown — so a swap
        # that moves a cached method onto an uncacheable reach refuses with the
        # running composition untouched.
        self._check_cache_applicability(ir, new_map)
        old_ir = self.ir
        # issue #3584: a successor that acquires an `effect lease` cannot be
        # swapped in place while the running generation holds the same lease:
        # the old generation's teardown runs the lease's own `undo l.revoke()`,
        # which retires the grant the successor's activation needs, so the
        # successor failed LeaseRefused AND the rollback failed the same way,
        # leaving the key without a provider. Refuse here, before any teardown,
        # so gen N keeps serving; unload + load raises the lease ticket instead
        # (`_enforce_lease_gate` at load). A live grant that is NOT the running
        # generation's own lease is not touched by its teardown, so a successor
        # covered by such a grant still swaps.
        running = {(lz["component"], lz["capability"])
                   for lz in _collect_lease_requests(old_ir)}
        for lz in _collect_lease_requests(ir):
            cap = lz["capability"]
            same_as_running = (lz["component"], cap) in running
            live = self._live_lease_grant(lz["component"], cap) is not None
            if same_as_running or not live:
                why = ("the running generation's teardown would revoke that "
                       "grant (the lease's own undo), so the successor could "
                       "not activate and the rollback would fail too"
                       if same_as_running else
                       "no live standing grant covers it, so the lease needs "
                       "a ticket first")
                raise SessionError(
                    f"swap refused before teardown: component "
                    f"`{lz['component']}` acquires `effect lease` on {cap}, and "
                    f"{why}. Unload and load instead: load raises the lease "
                    "ticket, approve it, mint the grant, and re-load")
        # item 334 disclosure gate: an AGENT-authored successor crosses the
        # trust boundary, so gen N's live OPERATOR state must not carry onto it
        # through any channel that is not explicitly declared AND §5-typed on
        # both sides. The item-53 accept-vs-export type gate is manifest-
        # threaded (compiler.py `handoffs` ambient) and never runs on propose's
        # STANDALONE decision compile, so run the disclosure gate HERE, before
        # any teardown — a refusal leaves gen N untouched (STATE_UNDISCLOSED),
        # never silently carried. Fail-closed.
        # issue #2423: this is a property of the AUTHOR, not of the migration
        # label. A swap through the authoring door defaults to generational
        # migration, so gating only `declared` let an agent-authored successor
        # inherit live operator instance state by default. Run the gate for
        # every agent-authored successor; an operator swap (agent_authored
        # False) keeps generational migration.
        # Issue #3293: an undo (`handoff_back`) and a rollback (`respawn`)
        # pass the restored generation's authorship, so the multi-realm rule
        # in `_restore_provider_state` applies and the history records who
        # wrote the code, but neither runs this gate. Neither captures
        # instances; a rollback captures no provider state at all, and an undo
        # carries a provider only across a hand-off whose restored shape
        # accepts the running one (`_handoff_back_pairs`). Nothing this gate
        # refuses can cross, and both stay escape hatches rather than
        # refusable changes.
        if migrate == "declared" or (
                agent_authored and migrate not in ("respawn", "handoff_back")):
            self._enforce_declared_disclosure(old_ir, ir)
        # issue #1446: render the successor while the running generation is still
        # up. The emitter's refusal is raised here, so a document the py tier
        # cannot lower is refused with gen N untouched and serving. It used to be
        # raised from `_prepare_module` after `_dispose_all`, which left the
        # session pointing at the refused composition with nothing providing.
        # issue #3383: a document this session has already rendered (undo, redo,
        # a reverted edit, a swap onto its own code) is not rendered again.
        rendered = self._render_cached(driver, ir)
        # capture BEFORE teardown — while the old instances are still live and
        # their state still exists (Q2). Empty unless something spawned, so a
        # non-instance swap is byte-identical to before. `declared` captures
        # too: the disclosure gate above has already refused every live template
        # the successor CHANGES, so what is still live here is a template the
        # successor re-declares with the same code (#2423) or drops outright.
        # The gate admits the former precisely because the state is re-seated on
        # the operator's own text, and the state-compat check in
        # `_reconcile_instances` refuses the latter rather than dropping it.
        # Without this capture a re-declared template passed the gate and then
        # came up cold, dropping the operator's state (issue #2673). `respawn`
        # stays cold-start (F4): rollback and undo route through it, and
        # capturing there would launder the rolled-back generation's writes.
        pre = (self._capture_instances(old_ir, ir)
               if migrate not in ("respawn", "handoff_back") else {})
        # item 53: capture each stateful *provider's* live state (its
        # effect-created world) before teardown too, so a component that
        # declared a `handoff` starts its successor warm. Admission (or, under
        # `declared`, the disclosure gate above) has already proved the
        # exported/accepted shapes are §5-compatible; this threads the value.
        # Empty unless a running provider declared a hand-off, so a stateless
        # swap is byte-identical to before. NOT captured under `respawn` (F4):
        # `respawn` is cold-start teardown (rollback routes through it), so
        # capturing there carried the SUCCESSOR generation's writes back onto the
        # predecessor's code — an agent generation's state laundered into the
        # operator code it rolled back to.
        handoff_pre = (self._capture_provider_state(old_ir)
                       if migrate != "respawn" else {})
        # issue #3293: an undo (migrate="handoff_back") carries a provider's
        # state back only across a `handoff` the restored generation declares
        # on the same slot AND whose shape accepts the running provider's. The
        # capture stays whole so `_abort_swap` can re-seat every running
        # provider; this names the slots allowed to cross on success.
        handoff_carry = None
        if migrate == "handoff_back":
            back = _handoff_back_pairs(old_ir, ir)
            handoff_carry = frozenset(
                slot for slot, info in handoff_pre.items()
                if info["component"] in back)
        # item 334 (EDGE 1): the keys gen N ACTUALLY served, captured before
        # teardown while its providers are still live. The health gate below
        # holds the successor to these — see `_assert_successor_activated`.
        pre_resolved = set(driver.resolved_keys())
        # issue #1751: and the components it was running PENDING, so the gate
        # does not hold the successor to a health its predecessor never had
        pre_pending = frozenset(
            name for name, fiber in driver.fibers.items()
            if driver.FiberState(fiber.state).name == "PENDING")
        return _SwapPlan(old_ir=old_ir, new_map=new_map, rendered=rendered,
                         pre=pre,
                         handoff_pre=handoff_pre, pre_resolved=pre_resolved,
                         agent_authored=(migrate == "declared" or agent_authored),
                         pre_pending=pre_pending, policy=migrate,
                         handoff_carry=handoff_carry)

    @_one_turn
    def _cut_over(self, driver, ir: dict, origin: dict | None,
                  plan: "_SwapPlan") -> dict:
        """Tear the running generation down and boot the successor in its place.
        From the teardown on, a failure of any kind reboots the predecessor
        (`_abort_swap`) so the running system keeps serving."""
        old_ir, new_map = plan.old_ir, plan.new_map
        pre, handoff_pre = plan.pre, plan.handoff_pre
        # an aborted swap restores the generation that was running, so its
        # update release (if any) comes back with it
        prior_applied = self.applied_release
        saved_previous, saved_previous_origin = self.previous, self.previous_origin
        saved_previous_authored = self.previous_agent_authored
        self.previous = self.ir
        self.previous_origin = self.origin
        self.previous_agent_authored = self._running_agent_authored()
        # item 473: the generation ends HERE — the teardown below is the point of
        # no return, and every earlier exit from `swap` is a refusal that leaves
        # gen N running and so must NOT seal it. Sealed before the dispose so the
        # measurement is of the generation that ran, with its providers still the
        # ones it ran with.
        self._seal_generation()
        self._run(driver._dispose_all(self.ir))
        driver.ir = self.ir = ir
        self.origin = origin
        self.draft = None  # a new generation makes any uncommitted edit stale
        self._generation += 1
        self._slo_begin_generation()
        # item 473: the successor is a rollout of its own, so its inputs are
        # read for a contract. Discovery REPLACES the binding when it finds one
        # and leaves it alone when it does not, so a swap to a composition that
        # declares a different `slo` block is measured against the block it
        # declares — never against its predecessor's.
        self._slo_discover(origin)
        self._slo_arm_trace()
        # item 245: install a fresh owner for the successor generation BEFORE its
        # load, exactly as `load` does, so every frame the successor builds joins
        # this generation's live-frame registry. Without this the successor's
        # frames captured the cleared ambient owner (None) and took the pre-245
        # implicit-commit path, so a post-swap witnessed mutation could never be
        # aborted (it was made permanent — the swap-owner-scoping data-loss bug).
        self._install_session_owner(ir)
        try:
            module = self._prepare_module(ir, plan.rendered)
            self._run(driver._load(ir, module))
            # item 334 (EDGE 1): the POST-ACTIVATION HEALTH GATE. `driver._load`
            # returns WITHOUT raising for the two most likely candidate faults —
            # item 372 makes a mid-body FAILED activation "honest and observable"
            # (non-raising, run.py:_settle) and leaves an unmet-requirement fiber
            # PENDING (also non-raising). Without a gate here, `swap` would have
            # already disposed gen N above and would now install a broken gen N+1
            # that provides nothing, with no gen N to fall back to — the exact
            # opposite of the revert guarantee. So assert the successor activated
            # CLEANLY and, if not, raise into the `_activation_error` branch below,
            # which routes to `_abort_swap` (revert to gen N, keep serving gen N).
            self._assert_successor_activated(ir, plan.pre_resolved,
                                             plan.pre_pending)
            # issue #3614: the successor is the composition now running.
            self._module = module
        except BaseException as exc:
            # item 372: the successor's activation did not complete — roll the
            # whole swap back to the predecessor (which activated cleanly) so the
            # running system keeps serving, and surface the loud diagnostic
            # rather than leaving a half-loaded generation reporting loaded.
            # `_abort_swap` reinstalls the owner around the predecessor reload.
            # Issue #1446: the same for any other failure past the teardown (a
            # fault while plugging the module or booting it). Only the item-372
            # activation failure is an answer; anything else is still re-raised
            # as the fault it is, after the rollback.
            self._abort_swap(old_ir, pre, saved_previous, saved_previous_origin,
                             handoff_pre,
                             saved_previous_authored=saved_previous_authored)
            self._record_generation(agent_authored=(
                self._history[-1].get("agentAuthored")
                if self._history else None))
            self._set_last_applied_release(prior_applied)
            if not isinstance(exc, _activation_error()):
                raise
            raise SessionError(
                f"swap rejected: {exc}. The running composition is untouched "
                f"(rolled back to the previous generation)."
            ) from None
        finally:
            # frames are built during the successor load; stop capturing so a
            # later, unrelated Frame does not join this generation's registry.
            driver.runtime.clear_session_owner()
        migration = None
        handoff = None
        if pre:
            try:
                migration = self._reconcile_instances(pre, policy=plan.policy)
            except driver.runtime.StateIncompatible as exc:
                # atomicity (Q4): unwind the whole swap and re-seat the original
                # instance state, so a rejected migration leaves nothing changed
                # and nothing half-migrated.
                self._abort_swap(old_ir, pre, saved_previous, saved_previous_origin,
                                 handoff_pre,
                                 saved_previous_authored=saved_previous_authored)
                raise SessionError(
                    f"swap rejected: a live instance's state cannot migrate onto "
                    f"the successor — {exc}. The running composition is untouched "
                    f"(rolled back to the previous generation, instance state "
                    f"intact). Dropping the state would be residue, so admission "
                    f"refuses it (docs/service-compat.md, state-compat gate)."
                ) from None
        if handoff_pre:
            try:
                handoff = self._restore_provider_state(
                    ir, handoff_pre, agent_authored=plan.agent_authored,
                    carry_slots=plan.handoff_carry)
            except driver.runtime.StateIncompatible as exc:
                # defence in depth: admission gates the *declared* shapes, but a
                # provider whose resource vector diverges from its declaration
                # still rolls the whole swap back rather than dropping state.
                self._abort_swap(old_ir, pre, saved_previous, saved_previous_origin,
                                 handoff_pre,
                                 saved_previous_authored=saved_previous_authored)
                raise SessionError(
                    f"swap rejected: a provider's hand-off state cannot cross onto "
                    f"the successor — {exc}. The running composition is untouched "
                    f"(rolled back to the previous generation, state intact). "
                    f"Dropping it would be residue (docs/state-handoff.md)."
                ) from None
        self._record_generation(agent_authored=plan.agent_authored)
        # item 246: the new generation's class map goes live atomically with the
        # composition, and the outstanding-ticket table is replaced (a ticket
        # issued against the previous generation is gone, not stale — its hash
        # gets the unknown-hash refusal and the caller re-issues).
        self._class_map = new_map
        # design 460 §3: the new generation installs a new class map, so the
        # surface epoch moves. `rollback` and `undo` both route through `swap`, so
        # each of them moves the epoch exactly once here.
        self._surface_epoch += 1
        self._tickets = {}
        self._ticket_refusals = {}
        self._ticket_proposers = {}
        self._ticket_pending_raisers = {}   # issue #3216: dies with the table
        # item 251 Slice 2: re-materialize the distilled rules against the new
        # generation. The H1 review bind (`_auto_reviewed`) persists across the
        # swap, so a component the swap moves INTO a rule's glob that was not in the
        # reviewed set suspends the rule (fail-closed), never silently carried.
        self._install_auto_approve_rules()
        # item 310: the new generation's cache index goes live atomically too, and
        # every prior-generation entry dies (a generation change is a liveness
        # event — a swapped provider may answer differently, so a stale entry is a
        # laundered result).
        self._install_cache_index(ir)
        state = self.state(drain=True)
        if migration is not None:
            state["migration"] = migration
        if handoff is not None:
            state["handoff"] = handoff
        return state

    # -- item 334 trust-boundary disclosure gate (F1-F5) -------------------

    def _enforce_declared_disclosure(self, old_ir: dict, new_ir: dict) -> None:
        """Refuse, BEFORE any teardown, an agent-authored successor that would
        inherit undisclosed operator (gen N) state across the trust boundary
        (roadmap item 334). Two channels carry live state across a swap:

        * The item-10 live-INSTANCE channel (F2/F3). It correlates old↔new
          purely by candidate-written template NAME and host CLASS, with no
          declared §5 type contract at any door — so an agent successor that
          CHANGES a template with live instances would inherit the running
          operator instance's state (an ungranted resource's product crossing by
          name into a `granted=[]` candidate). There is no way to DISCLOSE such a
          crossing, so a live instance whose template the successor changes
          refuses here rather than migrating. Quiesce it, or use a trusted
          operator swap. A template the successor re-declares with the SAME code
          (#2423 follow-up) is not a crossing: the state is re-seated on the
          operator's own text, so an unrelated edit still lands. The capture and
          re-seat are the generational ones, and they run under `declared` too
          (issue #2673). "Same code"
          covers the whole observable surface, not just the template's own
          entry: a successor that keeps the template byte-identical but CHANGES
          a component that spawns it (and so holds a handle to the migrated
          instances) can read the operator's state through that handle, so the
          holders are part of the identity and that case refuses too. A
          successor that ADDS a component requiring a service the template or a
          holder provides is new code reading the re-seated state through that
          service's method, so the consumers are part of the identity as well
          (the #2679 post-merge finding): an added consumer refuses.
        * The item-53 provider HAND-OFF channel (F1). It IS two-sided-declared
          (a `handoff` on both the predecessor and the successor), but propose's
          decision compile runs STANDALONE (no `manifest=`), so the accept-vs-
          export §5 gate (`admission._admit_handoff_replacement`, threaded off
          the running `handoffs` ambient) never runs — a `Map[Str,Int]` acceptor
          over an operator `Map[Str,Str]` export was admitted and migrated. Run
          that gate here, against the running exported shapes. A key the
          successor does not accept starts cold (no crossing); an accepted key
          whose declared type cannot hold the exported state refuses.

        Fail-closed: any refusal is raised as STATE_UNDISCLOSED before gen N is
        touched, so the running composition keeps serving unchanged."""
        runtime = self._driver.runtime
        old_templates = (old_ir.get("manifest") or {}).get("templates") or []
        new_templates = set((new_ir.get("manifest") or {}).get("templates") or [])
        old_codes = {name: _template_code(old_ir, name) for name in old_templates}
        for name in old_templates:
            if name not in new_templates or not runtime.live_instances(name):
                continue
            # only a template the successor CHANGES crosses the boundary. One
            # it re-declares unchanged, with the helpers and providers it calls
            # and the components that spawn it (its holders) unchanged too, is
            # the operator's own code, so the live instance's state lands on
            # the same text it ran on and the edit (unrelated to the template)
            # is allowed to land (#2423 follow-up). A changed HOLDER is a
            # crossing even when the template itself is byte-identical: the
            # holder's new method reads the re-seated state through its spawn
            # handle. An ADDED consumer of a holder's (or the template's)
            # provided service is the same crossing from the other side: the
            # holder's unchanged method hands it the re-seated state.
            old_code = old_codes[name]
            if old_code is not None and old_code == _template_code(new_ir, name):
                continue
            raise SessionError(
                f"template {name!r} has live instance state, and the successor "
                f"changes the template or the code that holds or reaches it. "
                f"The item-10 instance channel correlates old and new by "
                f"template name and host class alone: both candidate-written, "
                f"with no declared §5 type contract, so an agent-authored "
                f"successor cannot inherit a running instance's operator state "
                f"across the trust boundary. Quiesce the instances (or use a "
                f"trusted operator swap) before swapping. Nothing was swapped; "
                f"gen N is intact and still serving.",
                code="STATE_UNDISCLOSED",
                repair={
                    "target": f"template `{name}`",
                    "edit": f"re-declare `{name}` with the exact text gen N is "
                            f"running and keep the components that hold or "
                            f"reach it unchanged; or quiesce the live "
                            f"instances with `revl_unload` before proposing",
                    "reason": "an agent-authored successor cannot inherit a "
                              "running instance's operator state: the "
                              "instance channel matches old and new by "
                              "template name and host class alone, with no "
                              "declared hand-off type",
                })
        running = self._declared_handoffs(old_ir)
        accepts = self._declared_handoffs(new_ir)
        for key, exported in running.items():
            accepted = accepts.get(key)
            if accepted is None:
                continue  # the successor opts out of this key — starts cold
            if not compatible(accepted, exported):
                raise SessionError(
                    f"the successor's `handoff` on {key!r} accepts "
                    f"`{accepted}`, but the running provider exports "
                    f"`{exported}` — the declared hand-off types are not §5-"
                    f"compatible, so operator state cannot cross onto the "
                    f"agent-authored successor (the item-53 accept-vs-export "
                    f"gate never ran on the standalone decision compile). "
                    f"Nothing was swapped; gen N is intact.",
                    code="STATE_UNDISCLOSED",
                    repair={
                        "target": f"handoff `{key}`",
                        "edit": f"declare the successor's `handoff accept "
                                f"{key}` as a type that holds `{exported}`, or "
                                f"drop the handoff on `{key}` so the successor "
                                f"starts cold",
                        "reason": f"the declared hand-off types must be "
                                  f"compatible: the successor accepts "
                                  f"`{accepted}` but the running provider "
                                  f"exports `{exported}`",
                    })

    @staticmethod
    def _declared_handoffs(ir: dict) -> dict:
        """`{provided key: declared handoff type}` for every non-template
        component in `ir` that declares a `handoff`. Read statically off the IR
        (no live fibers), so it is safe to call before teardown."""
        templates = set((ir.get("manifest") or {}).get("templates") or [])
        out: dict = {}
        for comp in ir.get("components") or []:
            if comp.get("name") in templates:
                continue
            h = comp.get("handoff")
            if isinstance(h, dict) and h.get("key"):
                out[h["key"]] = h.get("type")
        return out

    # -- live-instance state migration (roadmap item 10) -------------------

    def _capture_instances(self, old_ir: dict, new_ir: dict) -> dict:
        """Snapshot the live instances of every template being swapped (Q1/Q2).

        Enumerated from the runtime's live-instance registry, in spawn order,
        so reconciliation correlates old↔new positionally. Records whether the
        template survives into the successor, so a *vanished* template's
        instances are caught by the gate rather than silently dropped."""
        runtime = self._driver.runtime
        old_templates = (old_ir.get("manifest") or {}).get("templates") or []
        new_templates = set((new_ir.get("manifest") or {}).get("templates") or [])
        pre: dict = {}
        for name in old_templates:
            handles = runtime.live_instances(name)
            if not handles:
                continue
            pre[name] = {
                "present": name in new_templates,
                "captured": [h.capture_state() for h in handles],
            }
        return pre

    def _reconcile_instances(self, pre: dict,
                             policy: str = "generational") -> dict:
        """Gate then migrate (Q2/Q3). Two passes so the whole cohort is checked
        before any of it is written — a single incompatible instance rejects the
        migration with nothing applied (Q4)."""
        runtime = self._driver.runtime
        plan: dict = {}
        for name, info in pre.items():
            captured = info["captured"]
            if not info["present"]:
                raise runtime.StateIncompatible(
                    f"template {name!r} is gone from the successor composition — "
                    f"its {len(captured)} live instance(s) have nowhere to land")
            new_handles = runtime.live_instances(name)
            if len(new_handles) != len(captured):
                raise runtime.StateIncompatible(
                    f"template {name!r} had {len(captured)} live instance(s); the "
                    f"successor spawned {len(new_handles)} — cannot correlate them")
            pairs = list(zip(new_handles, captured))
            for handle, cap in pairs:
                handle.check_state(cap)  # gate only, no mutation
            plan[name] = pairs
        report = {"policy": policy, "templates": {}}
        for name, pairs in plan.items():
            for handle, cap in pairs:
                handle.restore_state(cap)
            # operator visibility (item 53 rule, success case): name the count
            # of resources actually carried, so the report is honest about what moved.
            report["templates"][name] = {
                "instances": len(pairs), "migrated": True,
                "resources": sum(len(cap) for _, cap in pairs)}
        return report

    @_one_turn
    def _abort_swap(self, old_ir: dict, pre: dict,
                    saved_previous: dict | None,
                    saved_previous_origin: dict | None,
                    handoff_pre: dict | None = None, *,
                    saved_previous_authored: bool = True) -> None:
        """Undo a swap whose migration was rejected: tear down the rejected
        successor, reload the predecessor, and re-seat the captured state —
        both spawned-instance state and provider hand-off state — onto the
        re-loaded predecessor, so the composition is left exactly as if the
        swap had never been attempted."""
        driver = self._driver
        self._run(driver._dispose_all(self.ir))
        driver.ir = self.ir = old_ir
        self.origin = self.previous_origin
        self.previous, self.previous_origin = saved_previous, saved_previous_origin
        self.previous_agent_authored = saved_previous_authored
        self._generation += 1
        self._slo_begin_generation()
        # item 245: the reloaded predecessor is a fresh generation — install its
        # owner so its frames join the live-frame registry (else a subsequent
        # abort of the rolled-back session would restore nothing, the same bug the
        # swap successor had). Cleared once the reload's frames are all built.
        self._install_session_owner(old_ir)
        try:
            rendered = self._render_cached(driver, old_ir)
            module = self._prepare_module(old_ir, rendered)
            self._run(driver._load(old_ir, module))
            # issue #3614: the reloaded predecessor is the composition running.
            self._module = module
        finally:
            driver.runtime.clear_session_owner()
        for name, info in pre.items():
            for handle, cap in zip(driver.runtime.live_instances(name),
                                   info["captured"]):
                try:
                    handle.restore_state(cap)  # same template — always compatible
                except driver.runtime.StateIncompatible:  # pragma: no cover
                    pass
        # re-seat provider hand-off state onto the reloaded predecessor (same
        # component code — its resource vector matches, so this cannot reject).
        for key, info in (handoff_pre or {}).items():
            fiber = driver.fibers.get(info["component"])
            resources = self._frame_resources(fiber)
            for res, (_old_type, snap) in zip(resources, info["captured"]):
                if snap is not None:
                    try:
                        res.__revl_restore__(snap)
                    except Exception:  # pragma: no cover — defensive
                        pass

    def _assert_successor_activated(self, ir: dict,
                                    pre_resolved: set | None = None,
                                    pre_pending: frozenset | None = None) -> None:
        """The item-334 post-activation health gate (EDGE 1).

        `driver._load` returns cleanly even when the successor did not truly come
        up: item 372 makes a mid-body FAILED activation non-raising and leaves an
        unmet-requirement fiber PENDING. A swap that trusted the clean return
        would dispose gen N and install a broken gen N+1 that provides nothing.
        So assert, after the load, that the successor is HEALTHY:

          * no successor fiber is left FAILED or PENDING, and
          * every key the successor is RESPONSIBLE for providing resolves to a
            live provider (`driver.resolved_keys()`, run.py:878).

        Part 2's responsibility set has two halves.

        ROOT provisions — every key declared by a NON-template component. A
        template component's key is excluded here (`manifest.templates`, roadmap
        item 10): a template's provisions come up PER-INSTANCE through the
        dynamic instance layer, reached through the spawn handle, never at ROOT,
        so requiring ROOT resolution for them would reject every legitimate
        instance composition (tests/test_instance_migration.py). A template
        component also gets no top-level fiber of its own, so Part 1 never sees
        it, and a genuinely broken instance migration is caught by the
        state-compat gate in `_reconcile_instances`, not here.

        INHERITED provisions — every key gen N ACTUALLY SERVED (`pre_resolved`,
        captured in `swap` before teardown) that the successor still DECLARES.
        This half exists because `manifest.templates` is derived from the
        candidate's own `spawn` targets (lower.py) and is therefore CANDIDATE-
        CONTROLLED: naming its own provider in a `spawn` lifts that provider out
        of the static composition AND, under a templates-only exclusion, out of
        the gate — so a successor could declare `greeter`, provide it nowhere a
        caller can reach, and still be installed over a live gen N that was
        serving `greeter`. The exclusion may say "this key comes up
        per-instance"; it may not say "this key may stop existing while the
        composition keeps claiming it". Holding the successor to the keys its
        predecessor genuinely served closes that without judging keys the
        predecessor never provided: a composition may introduce a brand-new
        template-provided key (legitimately absent from ROOT), and may drop a
        key outright (the successor then no longer declares it, and `state()`
        and `Gate.propose` both report the smaller set honestly). What it may
        not do is claim a key it inherited and deliver nothing.

        A component gen N was ALREADY running PENDING (`pre_pending`, issue
        #1751) may come back PENDING: the swap does not make it worse, and
        refusing it made a composition with one legitimately pending component
        (an ambient host service this host does not supply, as
        `examples/app/notes.rvl`'s `NotesConsole` needs `webui`) impossible to
        swap at all, even to itself. Its root keys are not held against the
        successor either, since gen N never served them. Everything else stands:
        a FAILED fiber, a component that was ACTIVE and comes back PENDING, a
        new component that comes up PENDING, and a key gen N served that no
        longer resolves are all refused.

        On any failure, raise `ActivationError` so the enclosing `swap` catches it
        in its `_activation_error()` branch and routes to `_abort_swap` — reverting
        to gen N exactly as a raised activation fault does. `_dispose_all` in the
        predecessor reload has already run against the successor, so a witnessed
        effect the successor's activation performed before it faulted is reverted
        as part of the rollback (the 245 owner was installed before this load)."""
        ActivationError = _activation_error()
        driver = self._driver
        # 1) no successor fiber may be FAILED or PENDING, except one that was
        #    already PENDING in gen N (issue #1751).
        still_pending = set()
        for name, fiber in driver.fibers.items():
            state = driver.FiberState(fiber.state).name
            if state == "PENDING" and name in (pre_pending or ()):
                still_pending.add(name)
                continue
            if state in ("FAILED", "PENDING"):
                comp = next((c for c in (ir.get("components") or [])
                             if c.get("name") == name), {})
                keys = list((comp.get("provides") or {}).keys())
                if state == "FAILED":
                    # issue #2455: what says WHY the activation failed is the
                    # error cordis recorded on the fiber, and
                    # `_fiber_activation_error` is already the single reading
                    # of that record (`state()`, issue #1895), so reuse it here
                    # rather than deriving a second spelling of `fiber._error`.
                    # A fiber left FAILED by a cancelled `_LazyTask` records no
                    # error at all (item 372); say so rather than implying a
                    # record exists and is empty.
                    error = _fiber_activation_error(fiber)
                    reason = ("the successor fiber is FAILED after the swap "
                              "load: its activation did not complete and "
                              "recorded no error")
                    if error is not None:
                        reason = ("the successor fiber is FAILED after the "
                                  f"swap load: its activation raised "
                                  f"{error['type']}: {error['message']}")
                else:
                    # issue #2386: name the requirement that kept it PENDING
                    from .authoring_loop import pending_reason  # noqa: PLC0415

                    reason = pending_reason(ir, comp, driver.resolved_keys())
                raise ActivationError(
                    name, keys,
                    f"{reason}. A swap must not install a generation whose "
                    f"component failed to activate (FAILED) or has an unmet "
                    f"requirement (PENDING). item 372 makes both non-raising, "
                    f"so item 334's health gate rejects them here")
        # 2) every key the successor is responsible for must resolve to a live
        #    provider: the ROOT provisions (non-template declarations) plus the
        #    INHERITED ones (keys gen N actually served that the successor still
        #    declares — including through a component the candidate's own
        #    `manifest.templates` names, which is why the exclusion cannot be
        #    taken on the candidate's word alone).
        templates = set((ir.get("manifest") or {}).get("templates") or [])
        declared_root: set[str] = set()
        declared_all: set[str] = set()
        for comp in (ir.get("components") or []):
            keys = set((comp.get("provides") or {}).keys())
            declared_all |= keys
            if comp.get("name") not in templates and comp.get("name") not in still_pending:
                declared_root |= keys
        inherited = declared_all & set(pre_resolved or ())
        resolved = driver.resolved_keys()
        missing = sorted((declared_root | inherited) - resolved)
        if missing:
            demoted = sorted((inherited - declared_root) - resolved)
            detail = (
                f" Key(s) {demoted} were served by the previous generation and "
                f"are still declared by the successor, but its composition puts "
                f"them out of ROOT's reach — a swap may not retire a live "
                f"provision while still claiming it."
                if demoted else "")
            raise ActivationError(
                "<successor>", missing,
                "declared provided key(s) did not resolve to a live provider "
                "after the swap load — the successor composition would report "
                f"loaded while ROOT lacks the provision (item 334 health gate).{detail}")

    # -- provider state hand-off (roadmap item 53) -------------------------

    def _frame_resources(self, fiber) -> list:
        """The ordered vector of stateful host resources a live component's
        activation acquired (its `Map`s, …) — the same `frame._resources` the
        instance-migration path reads, but for a *composition-level* provider
        fiber rather than a spawned instance. `[]` when the component never
        activated (its provisions never came up) or the runtime tracks no
        frame for it."""
        if fiber is None:
            return []
        frame = self._driver.runtime._frame_for_ctx(fiber.ctx)
        return list(frame._resources) if frame is not None else []

    def _capture_provider_state(self, old_ir: dict | None) -> dict:
        """Snapshot the live state of every running provider that declared a
        `handoff` (item 53), keyed by `_handoff_slot`: the provided key and the
        frame's whole `isolate` placement (issue #2510).

        The value is the ordered `(resource_type, state)` vector of the
        provider's activation frame — captured while the old provider is still
        live and its world still exists, before teardown drops it. Keyed by
        provided key (not component name) so the successor's provider, which may
        be a differently-named component, is correlated by *what it provides*,
        and by the realm it provides it in, so a realm-scoped store never
        reaches a successor placed in another realm.

        A TEMPLATE component is skipped (F5): a template's live state is the
        item-10 per-INSTANCE concern (`_capture_instances`), not a composition-
        level provider hand-off. Capturing it here read the template component's
        own (instance-less) activation frame and reported a zero-resource
        provider hand-off — a spurious, misleading crossing record."""
        templates = set(((old_ir or {}).get("manifest") or {}).get("templates")
                        or [])
        pre: dict = {}
        for comp in (old_ir or {}).get("components") or []:
            if comp.get("name") in templates:
                continue
            handoff = comp.get("handoff")
            if not isinstance(handoff, dict) or not handoff.get("key"):
                continue
            fiber = self._driver.fibers.get(comp["name"])
            resources = self._frame_resources(fiber)
            captured = [
                (type(res),
                 res.__revl_state__() if hasattr(res, "__revl_state__") else None)
                for res in resources
            ]
            key = handoff["key"]
            # issue #2510: the slot is (key, placement realm), never the key
            # alone, so a successor in another realm cannot claim it
            pre[_handoff_slot(comp, key)] = {
                "component": comp["name"],
                "type": handoff.get("type"),
                "captured": captured,
            }
        return pre

    @staticmethod
    def _holds_state(resources) -> bool:
        """True when a resource vector carries state a cold start loses: a
        resource whose `__revl_state__` snapshot is non-empty. A resource with
        no `__revl_state__` (a `Pool`) is transient, so it carries none."""
        return any(Session._snapshot(res) for res in resources)

    @staticmethod
    def _snapshot(res):
        """Whether a resource holds state: its `__revl_state__` (a Map's
        emptiness, read without copying it), or None when it has none or is
        already closed (a closed resource holds nothing a cold start loses)."""
        if not hasattr(res, "__revl_state__"):
            return None
        try:
            data = getattr(res, "data", None)
            if isinstance(data, dict) and hasattr(res, "_check_open"):  # a Map
                res._check_open("__revl_state__")
                return bool(data)
            return res.__revl_state__()
        except Exception:  # noqa: BLE001 - a report, never a fault
            return None

    def live_state_components(self) -> list[str]:
        """The running components whose live state a cold start would discard
        (issue #2346): a provider whose activation frame holds non-empty state,
        and a template with a live instance that does. `revl_rollback` re-admits
        through `respawn`, which carries none of it; `revl_undo` now carries a
        provider's state back across a compatible `handoff` (issue #3293), so
        only the rest is what such an undo drops. Read-only."""
        driver = self._driver
        if driver is None or self.ir is None:
            return []
        templates = set((self.ir.get("manifest") or {}).get("templates") or [])
        held = set()
        for comp in self.ir.get("components") or []:
            name = comp.get("name")
            if name in templates:
                stateful = any(
                    self._holds_state(self._instance_resources(handle))
                    for handle in driver.runtime.live_instances(name))
            else:
                stateful = self._holds_state(
                    self._frame_resources(driver.fibers.get(name)))
            if stateful:
                held.add(name)
        return sorted(held)

    @staticmethod
    def _instance_resources(handle) -> list:
        """The resources a live template instance acquired at activation."""
        frame = handle._frame()
        return list(frame._resources) if frame is not None else []

    def _restore_provider_state(self, new_ir: dict, pre: dict,
                                agent_authored: bool = False,
                                carry_slots: frozenset | None = None) -> dict:
        """Thread each captured provider state onto the successor that
        re-provides its key (item 53). Two passes — check the whole cohort,
        then apply — so a single incompatible provider rejects with nothing
        half-written (the same atomicity the instance path guarantees).

        A captured key whose successor declares no `handoff` is *not* migrated:
        the successor opted out of inheriting the state (a deliberate, if lossy,
        author choice), so it starts cold rather than being force-fed a shape it
        never declared.

        Issue #2510: a capture is matched by `(key, placement)`, the placement
        being the frame's whole `isolate` map. A successor that accepts a key
        whose state was captured only under ANOTHER placement starts cold
        (`reason: "realm"` or `"placement"`), and a capture two successors
        could claim is copied to neither (`reason: "ambiguous"`); the report names both. Cold,
        not a refusal: the running state belongs to its realm, and a successor
        moved out of that realm is a different provider there, the same as a
        successor that declares no hand-off.

        An `agent_authored` successor inherits state only from a frame that
        places every key in one realm: resources are matched by position, so
        an agent could rewire a store of one realm to a key served in another
        behind an identical placement. A frame spanning realms starts cold
        (`reason: "multi-realm"`) unless the operator wrote the successor.

        Issue #3293: under an undo's `handoff_back` policy the caller passes
        `carry_slots`, the captures whose restored generation declares a
        compatible `handoff` in the restore direction (`_handoff_back_pairs`).
        A capture outside that set starts cold with `reason: "incompatible"`
        where a restored provider declares the key but its shape does not
        accept the running state; the undo still restores the code."""
        runtime = self._driver.runtime
        successors = _handoff_acceptors(new_ir)
        plan: list = []
        report: dict = _handoff_cold_report(successors, pre)
        for slot, info in pre.items():
            key = slot[0]
            claimants = successors.get(slot) or []
            if len(claimants) != 1:
                continue  # none accepts it (cold), or ambiguous (reported cold)
            comp = claimants[0]
            if carry_slots is not None and slot not in carry_slots:
                accepted = (comp.get("handoff") or {}).get("type")
                exported = info.get("type")
                report[_handoff_label(slot)] = _handoff_entry(slot, {
                    "component": comp["name"], "migrated": False,
                    "reason": "incompatible",
                    "note": (f"the restored generation accepts `{accepted}` "
                             f"on `{key}`, but the running provider exports "
                             f"`{exported}`: the declared hand-off types are "
                             f"not compatible in the restore direction, so it "
                             f"starts cold")})
                continue
            if agent_authored and _frame_spans_realms(slot[1]):
                report[_handoff_label(slot)] = _handoff_entry(slot, {
                    "component": comp["name"], "migrated": False,
                    "reason": "multi-realm",
                    "note": (f"the frame places its keys in more than one "
                             f"realm ({_placement_text(slot[1])}); an "
                             f"agent-authored successor does not inherit "
                             f"such a frame's state, so it starts cold")})
                continue
            # F1 defence in depth: the accept-vs-export §5 type gate. Admission
            # runs it when a manifest is threaded, and the `declared` disclosure
            # gate runs it before teardown, but a swap reached by any other path
            # (or a manifest-less admission) must still refuse a declared type
            # that cannot hold the exported state rather than laundering it —
            # e.g. an operator `Map[Str,Str]` re-typed as a successor
            # `Map[Str,Int]`, whose host class is the same `Map` so the vector
            # check below passes it through.
            accepted = (comp.get("handoff") or {}).get("type")
            exported = info.get("type")
            if not compatible(accepted, exported):
                raise runtime.StateIncompatible(
                    f"provider of {key!r}: the successor accepts state "
                    f"`{accepted}`, but the running provider exported "
                    f"`{exported}` — the declared hand-off types are not §5-"
                    f"compatible, so the state cannot migrate")
            captured = info["captured"]
            fiber = self._driver.fibers.get(comp["name"])
            resources = self._frame_resources(fiber)
            mismatch = _resource_mismatch(key, resources, captured)
            if mismatch is not None:
                if carry_slots is None:
                    raise runtime.StateIncompatible(mismatch)
                # issue #3293: an undo is the escape hatch. The declared types
                # accept the running state, but the runtime resource vector
                # does not match, so this slot starts cold and the undo still
                # restores the code; a forward swap refuses it whole (above).
                report[_handoff_label(slot)] = _handoff_entry(slot, {
                    "component": comp["name"], "migrated": False,
                    "reason": "resources",
                    "note": (f"{mismatch}. An undo does not refuse on this: "
                             f"the restored provider starts cold")})
                continue
            plan.append((slot, comp["name"], resources, captured))
        for slot, cname, resources, captured in plan:
            for res, (_old_type, snap) in zip(resources, captured):
                if snap is not None:
                    res.__revl_restore__(snap)
            report[_handoff_label(slot)] = _handoff_entry(slot, {
                "component": cname, "migrated": True,
                # honest count of what actually crossed (item 53 operator rule)
                "resources": sum(1 for _t, s in captured if s is not None),
            })
        return report or None

    def rollback(self, *, profile=None) -> dict:
        if self.previous is None:
            raise SessionError("no previous generation to roll back to")
        # The pointers are deliberately NOT cleared here. `swap` saves them
        # itself and reinstates the *current* generation as `previous` once it
        # completes, so clearing them first would only make the value it saves
        # None — and a rollback `swap` has to abort would then restore
        # `previous` to None, destroying the target. That loses the recovery
        # path precisely when a rollback was refused, which is the moment an
        # operator retries it (item 372's activation health gate refuses a
        # rollback to a generation that no longer activates).
        restored, restored_origin = self.previous, self.previous_origin
        # the restored generation runs whatever release it was updated to; the
        # version gate travels with the generation, not with the journal
        restored_release = (self._history[-2].get("appliedRelease")
                            if len(self._history) >= 2 else None)
        # issue #2525: the restored generation is a candidate like any other.
        # An untrusted author (`profile`, None for an operator) may not use it
        # to move an admitted provider out of its realm; refused here, before
        # any teardown.
        self._refuse_realm_removal(restored, profile)
        # what the cold start below discards, read BEFORE it runs (issue
        # #2424): afterwards the live state is already gone.
        held, unread = self._live_state_or_reason()
        withdrawn = (set(self._component_names(self.ir))
                     - set(self._component_names(restored)))
        generation = self._generation
        # rollback restores the *code* of the previous generation; it keeps
        # today's teardown semantics for instances (no cross-generation state
        # migration back), so it stays byte-identical to the pre-item-10 path.
        try:
            # issue #3293: the restored code keeps its own authorship, so the
            # generation this records says who wrote it, and a later undo to
            # it applies the same agent-authored hand-off rules.
            result = self.swap(restored, origin=restored_origin,
                               migrate="respawn",
                               agent_authored=self.previous_agent_authored)
        except Exception as error:  # noqa: BLE001 - re-raised below
            # The generation counter moves at the teardown and nowhere before
            # it, so a failure that left it alone left the running generation
            # untouched. One that moved it (the activation gate, a failed
            # reload, a fault in the boot itself) rebooted the generation that
            # was running, cold: its live state is gone although the rollback
            # did not complete, and the error says so (the verb attaches it to
            # the answer, issue #2444). A refusal is a `SessionError`; any
            # other fault is reported as a failure. Nothing was withdrawn: the
            # reloaded generation is the one that was running.
            if self._generation != generation:
                error.state_dropped = self._rollback_state_dropped(
                    held, unread, set(),
                    outcome="refused" if isinstance(error, SessionError)
                    else "failed")
            raise
        self._set_last_applied_release(restored_release)
        return result | {
            "rolledBack": True,
            "stateDropped": self._rollback_state_dropped(held, unread, withdrawn)}

    def _refuse_realm_removal(self, target: dict, profile) -> None:
        """Refuse a rollback target that moves a provider still admitted out of
        the realm the running generation places it in, for the author whose
        admission `profile` is given; None (an operator) is never refused
        (issue #2525). The G9 admission refusal becomes a `SessionError`,
        raised before anything is torn down."""
        from ..admit_profile import check_no_realm_removal  # noqa: PLC0415
        from ..errors import RevlError  # noqa: PLC0415

        try:
            check_no_realm_removal(self.ir, target, profile, None,
                                   self._former_realms)
        except RevlError as error:
            message = error.message + (f" ({error.hint})" if error.hint else "")
            raise SessionError(
                f"rollback refused: {message}. The running composition is "
                f"untouched.", code=error.code,
                plain=getattr(error, "plain", None)) from error

    def _live_state_or_reason(self) -> tuple[list[str], str | None]:
        """The components holding live state, or why that could not be read:
        a report, never a fault (issue #2424)."""
        try:
            return self.live_state_components(), None
        except Exception as exc:  # noqa: BLE001 - a report, never a fault
            return [], f"{type(exc).__name__}: {exc}"

    @staticmethod
    def _rollback_state_dropped(held: list[str], unread: str | None,
                                withdrawn: set[str], *,
                                outcome: str | None = None) -> dict:
        """The rollback's `stateDropped` (issue #2424): the `components` and
        `note` members of the undo dossier's (`_undo_state_dropped`).
        `components` names every running component the rollback takes down
        with live state, or that the restored generation no longer has. A
        rollback re-admits through `respawn`, a cold start that carries none of
        the generation it leaves (the F4 rule in `swap`). `note` is absent when
        the live state was read and nothing was lost. `outcome` is set for a
        rollback that did not complete after its teardown, `refused` (the swap
        refused it) or `failed` (a fault): the running generation came back
        cold, so the state is gone all the same."""
        out = {"components": sorted(withdrawn | set(held))}
        if held:
            out["note"] = undo_cold_start_note(held, None, done=True,
                                               tool="revl_rollback")
            if outcome is not None:
                out["note"] += (
                    f" The rollback itself was {outcome}: the generation that "
                    "was running was restarted cold in place.")
        elif unread is not None:
            out["note"] = (
                f"the running components' live state could not be read "
                f"({unread}), so a component whose state this cold start drops "
                f"may be missing from `components`")
        return out

    # -- the live SLO producer (roadmap item 473, issue #825) --------------
    #
    # The exit criterion of item 473 reads "a rollout predicted to breach a
    # declared SLO is refused, and a live breach triggers the declared fallback
    # or pause with an SLO receipt on the generation". `revl.slo` decides all of
    # it and `revl slo` already runs it over a RECORDED trace. What was missing
    # is the word LIVE: nothing called `slo.Monitor` from inside a generation,
    # so the receipt was attached by an operator's verb rather than produced by
    # the generation that earned it. This is that producer.
    #
    # Every method below short-circuits on `contract_from_ir(self.ir)` being
    # empty, so a composition that declares no `slo` block runs exactly the code
    # it ran before the producer existed: no trace is recorded, no WAL is read,
    # no history entry gains a member, and `state()` is byte-identical.

    def configure_slo(self, *, composition: str | None = None,
                      root: str | None = None, latch: str | None = None,
                      signer: str | None = None) -> dict:
        """Bind the contract document, where this session writes a pause or a
        halt, and who signs its receipts.

        `composition` is load-bearing and is not a convenience. An `slo` block
        is a COMPOSITION-level declaration and it lives on the composition row
        table's document (`RowTable.to_ir`'s conditional `slo` key); a
        `Session` runs the PROGRAM ir that `compile_files` produced from the
        sources that composition names, which carries no `slo` key and never
        has. The two documents are different documents, so the contract has to
        be named rather than assumed — `load` binds it automatically when the
        admission inputs name a composition document that declares one (see
        `_slo_discover`), and this is the explicit door for every other way a
        session is assembled.

        The latch is bound EXPLICITLY and is never taken from the ambient
        `REVL_ESTOP_LATCH`, for the reason `slo.pause` passes `env=False`: the
        operator E-Stop latch is the operator's, and a contract breach helping
        itself to it would be an operator action taken by a compiler (item 443
        rule E8). With no latch bound, a pause derives one from the WAL
        (`<wal>.estop`) and, failing that, reports itself NOT armed in the
        signed receipt rather than pretending to a stop it did not perform.
        """
        if composition is not None:
            if self._slo_bind(composition, root):
                self._slo_explicit = True
        if latch is not None:
            self._slo_latch = latch
        if signer is not None:
            self._slo_signer = signer
        return {"composition": self._slo_composition, "latch": self._slo_latch,
                "signer": self._slo_signer,
                "declared": sorted(self._slo_contract())}

    def _slo_bind(self, document: str, root: str | None = None) -> bool:
        """Read one composition document's `slo` block and bind it as this
        session's contract. Returns whether a contract was found.

        The declaration is read through `composition.sole_composition` and
        re-keyed by `_slo_responses` / `SLO_IR_KEYS`, which is the SAME pair of
        helpers `RowTable.to_ir` uses — so the contract a session measures and
        the contract the compile-time `G4` gate admitted are the same keys with
        the same units, rather than a second reading that could drift. The row
        table is deliberately NOT resolved: resolving reads every row's source
        to build a table this has no use for, and the `slo` block is a property
        of the declaration alone.
        """
        from ..composition import (_slo_responses,  # noqa: PLC0415
                                    _slo_windows, sole_composition)
        from ..parser import SLO_IR_KEYS, parse_file  # noqa: PLC0415

        decl = sole_composition(parse_file(document), document)
        if not decl.slo:
            return False
        self._slo_composition = document
        self._slo_ir = {
            "slo": {SLO_IR_KEYS[datum]: value for datum, value, _ in decl.slo},
            **({"slo_on_breach":
                {key: {"action": action, "divertTo": target}
                 for key, (action, target) in _slo_responses(decl).items()}}
               if decl.slo_responses else {}),
            # item 473 slice 3: the window, the sample floor and the
            # denominator, through the SAME `_slo_windows` helper `to_ir` uses,
            # so the contract a session measures carries the qualifiers the
            # compile-time document declared rather than a second reading of
            # them. Conditional for the reason the other two keys are.
            **({"slo_window": _slo_windows(decl)} if decl.slo_windows else {}),
        }
        return True

    def _slo_discover(self, origin: dict | None) -> None:
        """Bind the contract from the admission inputs, when they name a
        composition document that declares one.

        Best-effort by construction, and the direction of the failure is the
        point: a file that is not a composition, a composition with no `slo`
        block, a parse that raises — each leaves the session with no contract,
        which is exactly the state it was in before item 473. A contract can
        never be INVENTED here; it can only be found or not found. The `slo`
        substring pre-check keeps a load that has no contract to find from
        re-parsing its own sources.
        """
        if self._slo_explicit:
            return          # issue #3597: `configure_slo` already bound one
        for path in (origin or {}).get("files") or []:
            try:
                with open(path, encoding="utf-8-sig") as handle:
                    if not _declares_slo(handle.read()):
                        continue
                if self._slo_bind(path):
                    return
            except Exception:        # noqa: BLE001 — see the docstring
                continue

    def _slo_contract(self) -> dict:
        from .. import slo  # noqa: PLC0415 — lazy, pure

        return slo.contract_from_ir(self._slo_ir or self.ir)

    def _slo_wal(self) -> str | None:
        """The live WAL this generation is journaling to, or None. It is the
        source of the PER-CALL latency population: item 250 Slice 3a writes one
        `model-decision` record per model completion, at the crossing, carrying
        the same revl-measured bracket the trace hop carries."""
        wal = self.recorder.wal if self.recorder is not None else None
        return getattr(wal, "path", None) if wal is not None else None

    def _slo_document(self) -> str | None:
        """The composition document a divert would re-resolve: the one the
        contract was read off. A session whose contract was bound without a
        document names none, in which case `slo.admit_divert` refuses the
        divert BY NAME and the receipt carries the refusal — the honest
        outcome rather than a guess at which file was meant."""
        return self._slo_composition

    def _slo_arm_trace(self) -> None:
        """Record the causal trace for a composition that declares a contract.

        A contract is a request to be measured, and the measurement reads the
        events the runtime records. `_Driver.tracing` is otherwise only turned
        on by `--trace`/`--withdraw`, so without this a live generation under a
        declared SLO recorded no `load`/`withdraw` event and every duration read
        `insufficient`. Turned on and never off: a later generation that drops
        the block keeps recording, because a half-traced history is worse than a
        traced one and the cost is a dict per transition."""
        if self._driver is not None and self._slo_contract():
            self._driver.tracing = True

    def _slo_events(self) -> list:
        """This generation's causal events: the ones the driver has recorded
        since the generation BEGAN.

        Sliced by a CURSOR rather than filtered by the `gen` member, because
        the cursor is the one reading that cannot disagree with itself —
        `Session._generation` and `_Driver.generation` are incremented by
        different code on different paths (`apply` moves one and not the
        other), and a filter on a number that drifted would silently measure
        the empty set, which reads as a clean generation.

        The cursor marks the start of the GENERATION and is never moved by a
        measurement. That is what makes a receipt the account of the whole
        generation and a second seal of the same generation idempotent: if the
        cursor were advanced by each seal, an operator who called `slo_seal`
        mid-generation would leave the boundary measuring only the tail, and
        the tail's receipt would REPLACE the fuller one on the history entry.
        """
        driver = self._driver
        events = list(getattr(driver, "_events", None) or []) if driver else []
        return events[self._slo_cursor:]

    def _slo_begin_generation(self) -> None:
        """Mark where the new generation's populations start. Called at every
        point `_generation` is incremented, so each generation is measured over
        its own events and its own completions and never over a predecessor's.
        """
        from .. import slo  # noqa: PLC0415 — lazy, pure

        driver = self._driver
        self._slo_cursor = len(getattr(driver, "_events", None) or []) \
            if driver else 0
        self._slo_decisions = len(slo.decisions_from_wal(self._slo_wal()))
        self._slo_last = None

    def _slo_monitor(self, *, events: list, decisions: list):
        from .. import slo  # noqa: PLC0415 — lazy, pure

        return slo.Monitor(
            self._slo_contract(),
            composition=self._slo_document(),
            generation=self._generation,
            latch=self._slo_latch, wal=self._slo_wal(),
            key=slo.key_from_env(), signer=self._slo_signer,
            events=events, decisions=decisions)

    def _slo_attach(self, receipt: dict) -> bool:
        """File a receipt against its OWN generation's history entry.

        `slo.attach_generation` refuses a receipt whose `generation` is not the
        entry's, so a receipt can never be filed under a generation it was not
        issued against; the search below is by generation number for the same
        reason, rather than by position in a list bounded by `HISTORY_LIMIT`.
        """
        from .. import slo  # noqa: PLC0415 — lazy, pure

        for index, entry in enumerate(self._history):
            if entry.get("generation") == receipt.get("generation"):
                self._history[index] = slo.attach_generation(entry, receipt)
                return True
        return False

    def _slo_run(self, *, seal: bool) -> dict | None:
        """Run the declared contract over what this generation has done so far.

        `seal=True` is the GENERATION BOUNDARY: the generation is ending, so the
        receipt is signed whether or not anything breached, the observations are
        CONSUMED so the next generation starts from an empty population, and the
        receipt is filed on this generation's history entry. It takes NO action
        (`Monitor.record`): the generation being measured is about to be
        disposed or is already gone, so there is nothing left to divert or
        pause, and the latch a pause writes outlives the process — a boundary
        that dispatched would arm a stop against the SUCCESSOR, or against the
        next process to read that latch, for a breach neither committed.

        `seal=False` is the IN-FLIGHT probe a campaign drives between calls,
        and it is the one that ACTS: a breach it sees is a breach of a
        generation that is still running, so the declared response is
        dispatched. Nothing is consumed, so the generation's population keeps
        growing and the boundary still sees the whole of it.

        Returns None — having touched nothing at all — when no contract is
        declared.
        """
        from .. import slo  # noqa: PLC0415 — lazy, pure

        if self._driver is None or not self._slo_contract():
            return None
        events = self._slo_events()
        decisions = slo.decisions_from_wal(self._slo_wal())[self._slo_decisions:]
        monitor = self._slo_monitor(events=events, decisions=decisions)
        verdict = monitor.record() if seal else monitor.observe()
        if verdict is None:
            return None
        if seal and monitor.receipt is not None:
            verdict["attached"] = self._slo_attach(monitor.receipt)
        verdict["receipt"] = monitor.receipt
        # A pause this session's own contract armed is a SESSION-level fact from
        # here on: `slo.paused` reads the latch back and answers None for a halt,
        # so a halted session can never be reported as merely paused.
        dispatch = verdict.get("dispatch") or {}
        if dispatch.get("action") in (slo.PAUSE, slo.HALT) and dispatch.get("armed"):
            self._slo_paused = slo.paused(dispatch.get("latch"))
        self._slo_last = verdict
        return verdict

    def _seal_generation(self) -> dict | None:
        """The generation boundary. Called at every point a live generation
        stops being the live one: a swap (before the teardown that ends it), an
        apply, and the session teardown. Never raises into the transition it is
        recording — a measurement that cannot complete must not be able to break
        the change it was measuring, the same discipline `_record_generation`
        keeps for a snapshot it cannot build."""
        try:
            return self._slo_run(seal=True)
        except Exception:            # noqa: BLE001 — see the docstring
            return None

    def slo_seal(self) -> dict:
        """Seal the live generation now: measure, sign the receipt and file it
        on this generation's history entry. The operator/agent door onto the
        boundary act, and like every boundary it RECORDS rather than acts —
        `slo_observe` is the verb that takes the declared response."""
        verdict = self._seal_generation()
        if verdict is None:
            return {"declared": False,
                    "note": "the running composition declares no `slo` block"}
        return self._slo_report(verdict)

    def slo_observe(self) -> dict:
        """Measure the live generation IN FLIGHT, without consuming anything.

        This is the verb a self-improvement campaign drives: it runs the same
        contract the boundary runs, takes the same declared response on a
        breach, and leaves the generation's population intact so the boundary
        still measures the whole run. A breach here is a LIVE breach — the
        generation is still running when the pause is armed.
        """
        verdict = self._slo_run(seal=False)
        if verdict is None:
            return {"declared": False,
                    "note": "the running composition declares no `slo` block"}
        return self._slo_report(verdict)

    def _slo_report(self, verdict: dict) -> dict:
        return {
            "declared": True,
            "generation": self._generation,
            "verdicts": verdict["verdicts"],
            "breached": verdict["breached"],
            "notHolding": verdict["notHolding"],
            "action": verdict["action"],
            "dispatch": verdict.get("dispatch"),
            "attached": verdict.get("attached", False),
            "receipt": verdict.get("receipt"),
            "signed": verdict.get("receipt") is not None,
            # Stated rather than implied: with no signing key in the environment
            # there is no receipt, and an unsigned measurement is not a receipt
            # on the generation. `revl.slo.KEY_ENV` / `KEY_FILE_ENV` name it.
            **({} if verdict.get("receipt") is not None else
               {"unsigned": "no signing key (REVL_SLO_KEY / REVL_SLO_KEY_FILE), "
                            "so this measurement carries no receipt"}),
        }

    def slo_status(self) -> dict:
        """What the contract is, and what this session last measured against it.
        Read-only: it takes no measurement and dispatches nothing."""
        from .. import slo  # noqa: PLC0415 — lazy, pure

        contract = self._slo_contract()
        last = self._slo_last
        return {
            "declared": bool(contract),
            "generation": self._generation,
            "contract": {k: v.get("target") for k, v in contract.items()},
            "onBreach": {k: v.get("action") for k, v in contract.items()},
            "latch": self._slo_latch,
            "paused": self.slo_paused(),
            "signable": slo.key_from_env() is not None,
            "lastVerdict": (None if last is None else
                            {"generation": last["body"].get("generation"),
                             "breached": last["breached"],
                             "notHolding": last["notHolding"],
                             "action": last["action"]}),
            "receipts": [e["generation"] for e in self._history
                         if e.get("sloReceipt") is not None],
        }

    def slo_paused(self) -> dict | None:
        """The pause in force on this session, or None.

        Re-read from the latch on every call rather than trusted from the member
        set when it was armed: `revl estop --clear` removes the latch from
        another terminal, and a session that kept reporting paused after the
        stop was lifted would be reporting a state it is not in.
        """
        from .. import slo  # noqa: PLC0415 — lazy, pure

        if self._slo_paused is None:
            return None
        live = slo.paused(self._slo_paused.get("latch"))
        if live is None:
            self._slo_paused = None
        return live

    # -- generation history and undo (roadmap item 65) ---------------------

    def _record_generation(self, readmittable: bool = True, *,
                           agent_authored: bool | None = None) -> None:
        """Append the now-live generation to the retained history.

        The entry is a *re-admittable snapshot* (item 15's persist bundle) plus
        the compiled IR — the snapshot is what an undo replays through the gate,
        the IR is what the dossier reads its boundary surface off. A generation
        without recorded sources snapshots to None: it stays in the history for
        the count and the crossing report, but an undo *to* it is refused rather
        than rehydrated (docs/generation-history.md).

        `readmittable=False` forces the snapshot to None even when an origin is
        present — the apply path uses it, because a plan-artifact apply leaves
        `origin` reproducing the *pre-apply* sources, which must never stand in
        as the post-apply generation's re-admission bundle.

        `agent_authored` is the authorship the admitting change ran under
        (`_SwapPlan.agent_authored`, or the load's compile report); an undo
        to this generation restores the same code, so it applies the same
        agent-authored hand-off rules (issue #3293). None leaves it unknown:
        the entry has no `agentAuthored`, which reads as agent-authored."""
        from .persist import build_snapshot  # noqa: PLC0415 — lazy

        # best-effort: a files-based origin materializes by reading the source
        # off disk, which can fail if the file has since moved (e.g. a session
        # restored from a snapshot whose original file is gone). History capture
        # must never break the change it is recording, so a snapshot that cannot
        # be built leaves the entry present but not re-admittable (snapshot=None).
        snap = None
        if readmittable:
            try:
                snap = build_snapshot(self.ir, self.origin, self.config,
                                      self.recorder is not None)
            except OSError:
                snap = None
        entry = {
            "generation": self._generation,
            "snapshot": snap,
            "ir": self.ir,
            "origin": self.origin,
        }
        if agent_authored is not None:
            entry["agentAuthored"] = bool(agent_authored)
        # consumed here: a generation recorded without a `_prepare_module`
        # (an apply) must not carry the previous generation's digest
        offered, self._render_offered = self._render_offered, None
        if offered is not None:
            entry["renderOffered"] = offered
        self._history.append(entry)
        # issue #2586: each component's realm set as last admitted, kept past
        # its withdrawal, so a later change cannot add the name back outside
        # the realms a rule written by realm selected it by. Not bounded by
        # the retention below: aging out must not reopen the gap.
        from ..admit_profile import _realm_sets  # noqa: PLC0415 — lazy
        self._former_realms.update(_realm_sets(self.ir or {}))
        # bounded retention: the oldest generations age out. `undo --to` below
        # the floor is refused (see `undo`) instead of reaching for one gone.
        if len(self._history) > HISTORY_LIMIT:
            del self._history[:-HISTORY_LIMIT]

    def _running_agent_authored(self) -> bool:
        """The running generation's authorship as its history entry records
        it (issue #3293). Fails closed: an entry without the key, or no
        history at all, reads as agent-authored."""
        entry = self._history[-1] if self._history else {}
        return bool(entry.get("agentAuthored", True))

    def _set_last_applied_release(self, release: dict | None) -> None:
        """Stamp (or clear) the update release the newest generation runs.

        The release is part of the generation, not of the update journal: the
        journal is a log, and a writer who can append to it must not be able to
        move the version gate. The stamp lives on the history entry and in its
        snapshot meta beside `approval`, so an undo or a restore carries it.
        """
        if not self._history:
            return
        entry = self._history[-1]
        snapshot = entry.get("snapshot")
        if release is None:
            entry.pop("appliedRelease", None)
            if snapshot is not None:
                (snapshot.get("meta") or {}).pop("appliedRelease", None)
            return
        entry["appliedRelease"] = dict(release)
        if snapshot is not None:
            snapshot.setdefault("meta", {})["appliedRelease"] = dict(release)

    def record_applied_release(self, release: dict | None) -> None:
        """Record the update release the generation that just became live runs.

        Called by the update apply after its swap passed the health check. A
        generation a swap or restore admitted without an update carries no
        release, so the version gate reads it as unknown rather than trusting a
        journal a local writer can append to.
        """
        self._set_last_applied_release(release)

    @property
    def applied_release(self) -> dict | None:
        """The release the running generation was updated to, or None."""
        if not self._history:
            return None
        release = self._history[-1].get("appliedRelease")
        return dict(release) if release else None

    @property
    def last_applied_release(self) -> dict | None:
        """The newest release any retained generation was updated to."""
        for entry in reversed(self._history):
            release = entry.get("appliedRelease")
            if release:
                return dict(release)
        return None

    def forget_applied_release(self, plan_hash: str | None) -> None:
        """Drop an applied release a rollback consumed from the history.

        The generation it produced stays in the history (it ran), but it is no
        longer the last applied release: a rollback consumes its apply, so the
        version gate must not keep counting it.
        """
        for entry in self._history:
            release = entry.get("appliedRelease")
            if not release or release.get("planHash") != plan_hash:
                continue
            entry.pop("appliedRelease", None)
            snapshot = entry.get("snapshot")
            if snapshot is not None:
                (snapshot.get("meta") or {}).pop("appliedRelease", None)

    def history_document(self) -> dict:
        """The retained history as a portable document: the generation numbers
        and their re-admittable snapshots. A consumer (the `revl undo` CLI)
        replays it into a fresh session to reach the same live history, then
        undoes. Versioned in the additive-only spirit of the interchange
        format — gate on the MAJOR, ignore unknown members."""
        return {
            "kind": "revl.generation-history",
            "schemaVersion": "1.0",
            "current": self._generation,
            "generations": [
                {"generation": e["generation"], "snapshot": e["snapshot"],
                 # item 65: the update release this generation runs, when it
                 # was admitted by an update apply. Additive and
                 # omit-by-default, so a history with no update is unchanged.
                 **({"appliedRelease": e["appliedRelease"]}
                    if e.get("appliedRelease") is not None else {}),
                 # item 473: the generation's own signed SLO receipt, present
                 # only when it ran under a declared contract and a signing key
                 # was configured. Additive and omit-by-default, so a history of
                 # generations that declared no `slo` block is byte-identical,
                 # and `revl plan`'s E4 reads THESE bytes rather than a second
                 # derivation of them.
                 **({"sloReceipt": e["sloReceipt"]}
                    if e.get("sloReceipt") is not None else {}),
                 # issue #3597: the sha256 of the host-offered module text the
                 # generation ran. Additive and omit-by-default.
                 **({"renderOffered": e["renderOffered"]}
                    if e.get("renderOffered") is not None else {})}
                for e in self._history
            ],
        }

    def _component_names(self, ir: dict | None) -> list[str]:
        return [c.get("name") for c in (ir or {}).get("components") or []]

    def _undo_dossier(self, current: dict, target: dict,
                      live: tuple[list[str], str | None]) -> dict:
        """The undo plan/dossier — computed like any other change (item 65).

        An undo is a swap to the target generation's shape, so its delta is
        `plan.plan(target sources vs the running IR)`: what unloads, what
        provisions/components drop (item 53's honesty, in reverse), the reactive
        cascade. On top of that it enumerates the boundary crossings the interim
        generations made that no undo can un-emit — compensation is not
        inversion (paper §6.1; docs/erase-report.md)."""
        from ..plan import plan as build_plan  # noqa: PLC0415 — read-only reuse
        from ..audit_diff import audit_report, crossings  # noqa: PLC0415

        sources = target["snapshot"]["sources"]
        # components the running composition has but the target lacks are
        # *withdrawn* by the undo — name them via `replacing` so the plan's
        # teardown/withdrawn buckets are accurate for a whole-composition revert.
        running_names = set(self._component_names(self.ir))
        target_names = set(self._component_names(target["ir"]))
        replacing = tuple(sorted(running_names - target_names))
        p = build_plan(source=sources.get("source"), files=sources.get("files"),
                       modules=sources.get("modules"), manifest=self.ir,
                       replacing=replacing)

        # what boundary crossings the interim generations made that no undo can
        # un-emit. Every generation strictly after the target, up to and
        # including the current one, was live and could reach the boundary; the
        # union of their G8 surfaces is exposure the code-undo cannot reverse.
        target_cross = crossings(audit_report(target["ir"]))
        interim: list[dict] = []
        union: set[str] = set()
        for entry in self._history:
            if entry["generation"] > target["generation"]:
                cr = crossings(audit_report(entry["ir"]))
                union |= cr
                interim.append({"generation": entry["generation"],
                                "crossings": sorted(cr)})
        unemittable = {
            "crossings": sorted(union),
            "givenUp": sorted(union - target_cross),
            "persisting": sorted(union & target_cross),
            "interim": interim,
            "note": (
                "these boundary crossings were reachable by the interim "
                "generations while they were live; undoing their code cannot "
                "un-emit what already left the system (compensation is not "
                "inversion — paper §6.1, docs/erase-report.md). `givenUp` are "
                "reaches the target generation no longer has: authority "
                "relinquished going forward, yet already exercised and possibly "
                "observed downstream."),
        }
        return {
            "fromGeneration": current["generation"],
            "toGeneration": target["generation"],
            "admissible": p["admissible"],
            "unloads": p["cascade"]["withdrawn"],
            "stateDropped": self._undo_state_dropped(p, target["generation"],
                                                     target["ir"], live),
            "cascade": p["cascade"],
            "provisions": p["provisions"],
            "unemittableCrossings": unemittable,
        }

    def undo_carried_components(self, generation: int) -> list[str]:
        """The running components whose live state an undo to `generation`
        carries back (issue #3293), for the forward call's `undoNote`. Empty
        when the live state cannot be read: the advice stays conservative."""
        entry = next((e for e in self._history
                      if e["generation"] == generation), None)
        if entry is None or entry.get("ir") is None:
            return []
        back = _handoff_back_pairs(self.ir, entry["ir"])
        try:
            held = self.live_state_components()
        except Exception:  # noqa: BLE001 - the note is advice; nothing carried
            return []
        return [name for name in held if name in back]

    def _undo_state_dropped(self, p: dict, to: int, target_ir: dict | None,
                            live: tuple[list[str], str | None]) -> dict:
        """The dossier's `stateDropped` (issues #2346 and #3293). An undo
        carries a provider's live state back across a `handoff` both the
        running and the restored generation declare on the same slot, when
        the restored shape accepts the running one in the restore direction
        (`_handoff_back_pairs`). Every other running component that holds live
        state still starts cold, as the target's withdrawn components do, and
        is named here with a note that says so. A failure to read the live
        state is said in the note, and never stops the undo. `live` is the
        running components' state as `_live_state_or_reason` read it.

        This is the plan, read before the undo runs. A completed undo settles
        it against what really crossed (`_settle_undo_carry`)."""
        back = _handoff_back_pairs(self.ir, target_ir or {})
        held, unread = live
        carried = [name for name in held if name in back]
        dropped = [name for name in held if name not in back]
        out = {
            "provisions": p["provisions"]["withdrawn"],
            # a carried provider may be named differently in the restored
            # generation (the correlation is the provided key), so the plan can
            # list the running component as withdrawn even though its state
            # crosses back. Only a component whose state really crosses is
            # removed; a stateless one the target withdraws stays named, as
            # before.
            "components": sorted((set(p["components"]["withdrawn"])
                                  | set(dropped)) - set(carried)),
            "teardownOrder": p["teardownOrder"],
        }
        if carried:
            out["carried"] = sorted(carried)
        if dropped:
            out["note"] = undo_dropped_state_note(dropped, to, done=True,
                                                  carried=sorted(carried))
        elif unread is not None:
            out["note"] = (
                f"the running components' live state could not be read "
                f"({unread}), so a component whose state this cold start drops "
                f"may be missing from `components`")
        return out

    def undo(self, to: int | None = None, *, profile=None) -> dict:
        """Return to an earlier generation — and be, itself, a gated change.

        `undo()` returns to generation N−1; `undo(to=g)` to any still-retained
        generation `g`. The target's sources are re-admitted through the *same*
        gate a live swap runs (compile + admission): a target the current
        checker rejects is refused, never bypassed — an undo that skipped the
        gate would be the one unverified path into a running system. The report
        computed alongside is the undo's dossier (`_undo_dossier`)."""
        self._require()
        if len(self._history) < 2:
            raise SessionError(
                "no earlier generation to undo to — only the current "
                "generation is in the history")
        current = self._history[-1]
        if to is None:
            target = self._history[-2]
        else:
            matches = [e for e in self._history if e["generation"] == to]
            if not matches:
                retained = [e["generation"] for e in self._history]
                raise SessionError(
                    f"generation {to} is not in the retained history "
                    f"(retained: {retained}) — it never ran, or it has aged out "
                    f"of the bounded history (the last {HISTORY_LIMIT} kept)")
            target = matches[-1]
            if target is current:
                raise SessionError(
                    f"generation {to} is already the running generation — "
                    f"nothing to undo")
        if target["snapshot"] is None:
            raise SessionError(
                f"generation {target['generation']} was loaded without recorded "
                f"sources, so it cannot be re-admitted — undo replays the "
                f"target's sources through the gate, and there are none to "
                f"replay (it is not rehydrated past the gate)")

        # the dossier is computed against the *pre-undo* live composition
        live = self._live_state_or_reason()
        dossier = self._undo_dossier(current, target, live)
        back = _handoff_back_pairs(self.ir, target["ir"] or {})

        # the gate: re-admit the target's sources exactly as a swap would. A
        # rejected recompile is a *result* (the running system is untouched),
        # not a crash — the undo never bypasses admission.
        from ..errors import RevlError  # noqa: PLC0415
        from ..diagnostics import classify  # noqa: PLC0415
        from .persist import _origin_from, _recompile, admitted_name  # noqa: PLC0415

        try:
            target_ir = _recompile(target["snapshot"]["sources"],
                                   admitted_name(target["snapshot"]))
            # issue #2525: an untrusted author (`profile`, None for an
            # operator) may not undo an admitted provider out of its realm;
            # refused like any target that no longer admits, before it goes
            # live.
            from ..admit_profile import check_no_realm_removal  # noqa: PLC0415
            check_no_realm_removal(self.ir, target_ir, profile, None,
                                   self._former_realms)
        except RevlError as error:
            diag = classify(error)
            # nothing ran, so no state was dropped: the lists (`components`
            # and `carried`) stay as the plan of what would have dropped and
            # what would have crossed, but the note saying it "is dropped"
            # does not apply
            dossier["stateDropped"].pop("note", None)
            return {
                "undone": False,
                "refused": True,
                "toGeneration": target["generation"],
                "reason": (
                    f"generation {target['generation']} no longer admits — "
                    f"{diag.get('message', str(error))}. The running composition "
                    f"is untouched: an undo is a gated change, and a target the "
                    f"current checker rejects is refused (never a bypass)."),
                "diagnostics": [diag],
                "dossier": dossier,
                "state": self.state(drain=True),
            }

        # execute: the undo IS an admitted swap through the same gate. `swap`
        # enforces the sandbox and appends the resulting generation to the
        # history, so an undo can itself be undone (git-revert of a git-revert).
        origin = _origin_from(target["snapshot"]["sources"])
        # The portable snapshot intentionally contains source inputs only, but
        # this in-process history entry also retains the exact disclosure
        # provenance from the generation's admitting compile.
        target_origin = target.get("origin") or {}
        if AUTHORED_HOST_BODIES_KEY in target_origin:
            origin[AUTHORED_HOST_BODIES_KEY] = list(
                target_origin[AUTHORED_HOST_BODIES_KEY] or [])
        # issue #3293: an undo now carries running state into the restored
        # code, so the code's authorship decides the agent-authored hand-off
        # rules (the multi-realm one), exactly as the forward swap to it did.
        try:
            state = self.swap(target_ir, origin=origin,
                              migrate="handoff_back",
                              agent_authored=bool(
                                  target.get("agentAuthored", True)))
        except ApprovalRequired as error:
            error.host_bodies = list(
                origin.get(AUTHORED_HOST_BODIES_KEY) or [])
            raise
        _settle_undo_carry(dossier["stateDropped"], live[0], back,
                           state.get("handoff"), target["generation"])
        # undo restores a generation, so it restores that generation's release
        self._set_last_applied_release(target.get("appliedRelease"))
        return {
            "undone": True,
            "toGeneration": target["generation"],
            "generation": self._generation,
            "dossier": dossier,
            **state,
        }

    # -- apply a plan artifact (docs/apply.md) -----------------------------

    def _provided_keys(self) -> list[str]:
        """The keys currently *served* — a declared key whose provider is
        inactive reads as absent, which is what drift and step-verification
        both want to see. Resolved in each provider's placement realm
        (`resolved_keys`, the same surface as `state()`'s `providedKeys`), so
        a key isolated in `realm("wa")` is served, not absent (issue #1513)."""
        driver = self._driver
        if driver is None:
            return []
        return sorted(driver.resolved_keys())

    def _live_fingerprint(self) -> dict:
        """The live composition in the same shape `apply.fingerprint` derives
        from an IR — but provisions are the ones *actually served now*, so a
        component that has drifted to PENDING since planning shows up as a
        vanished provision, not a phantom one."""
        from ..run import _components, _load_order  # noqa: PLC0415 — lazy

        ir = self.ir or {}
        driver = self._driver
        provisions = []
        for comp in _components(ir):
            isolate = comp.get("isolate") or {}
            for key in comp.get("provides") or {}:
                # per provider, in ITS placement realm (issue #1513): a key
                # provided in two realms is two provisions, each live or not.
                if driver is not None and driver._resolve_provision(
                        key, isolate.get(key)) is not None:
                    provisions.append({"key": key, "provider": comp["name"]})
        return {
            "components": sorted(c["name"] for c in _components(ir)),
            "loadOrder": list(_load_order(ir)),
            "provisions": sorted(provisions, key=lambda p: (p["key"], p["provider"])),
        }

    def live_state(self) -> dict:
        """What the running fibers know that the static graph does not — the
        input a live query folds into its envelope (query.as_live).

        `servedKeys` is the set actually served *now* (a provider that drifted
        to an inactive state drops out); `componentStates` is each fiber's live
        state; `generation` is which world (post-swap) this is."""
        driver = self._driver
        states = {}
        if driver is not None:
            states = {name: driver.FiberState(fiber.state).name
                      for name, fiber in driver.fibers.items()}
        return {
            "generation": self._generation,
            "servedKeys": self._provided_keys(),
            "componentStates": states,
        }

    async def _plug(self, name: str, module, ir: dict) -> None:
        """Bring one component up from `module`, awaiting an async body exactly
        as `run._Driver._load` does for the whole composition."""
        driver = self._driver
        body = getattr(module, name, None)
        if body is None:
            raise SessionError(
                f"the composition has no component `{name}` to load — the plan "
                "artifact is inconsistent with its resulting IR")
        fiber = driver.root.plugin(body,
                                   _component_config(ir, driver.config, name))
        driver.fibers[name] = fiber
        await driver._flush()
        if fiber.state == driver.FiberState.LOADING:
            try:
                await asyncio.wait_for(asyncio.shield(fiber), 2)
            except asyncio.TimeoutError:
                pass
        await driver._flush()

    def _apply_one(self, op: dict, module) -> dict:
        """Perform one plan operation and read the live effect back."""
        driver = self._driver
        name = op["name"]
        if op["op"] == "dispose":
            fiber = driver.fibers.pop(name, None)
            if fiber is not None:
                self._run(fiber.dispose())
                self._run(driver._flush())
            return {"name": name, "absent": name not in driver.fibers,
                    "state": None, "providedKeys": self._provided_keys()}
        if op["op"] == "load":
            self._run(self._plug(name, module, driver.ir))
            fiber = driver.fibers.get(name)
            state = driver.FiberState(fiber.state).name if fiber is not None else None
            return {"name": name, "absent": fiber is None, "state": state,
                    "providedKeys": self._provided_keys()}
        raise SessionError(f"unknown apply operation {op['op']!r}")

    @staticmethod
    def _restore_entry(name: str, state: str | None) -> dict:
        """The rollback-ledger entry for a component the rollback re-loaded.

        R-C12 (issue #538): a rollback that re-loads a torn-down component must
        NOT report the restore as done unless the component actually came back
        up. The re-load (`_plug`) can leave the fiber `FAILED` — or the body can
        raise on the way back — without the previous generation being live
        again; reporting `{"undo": "restore"}` regardless told the operator a
        restore happened when it did not. A component that came up `ACTIVE` is
        reported exactly as before (a clean restore); anything else is reported
        as an INCOMPLETE restore carrying the observed state, so a failed
        re-boot reads as the residue it is."""
        if state == "ACTIVE":
            return {"undo": "restore", "name": name}
        return {"undo": "restore", "name": name,
                "restored": False, "state": state}

    def _rollback_apply(self, applied: list[dict], running_module,
                        running_ir: dict) -> list[dict]:
        """Undo the applied prefix, last-in-first-out, by derived inverses: a
        load's inverse is a dispose, a teardown's inverse is a re-load of the
        withdrawn body from the pre-apply composition."""
        driver = self._driver
        rolled: list[dict] = []
        for op in reversed(applied):
            name = op["name"]
            if op["op"] == "load":
                fiber = driver.fibers.pop(name, None)
                if fiber is not None:
                    self._run(fiber.dispose())
                    self._run(driver._flush())
                rolled.append({"undo": "dispose", "name": name})
            else:  # dispose -> re-load the component that was torn down
                # R-C12: observe whether the re-load actually brought the
                # component back up. A body that raises on re-boot is a failed
                # restore (residue), not a rollback crash, so it is caught and
                # reported through `_restore_entry` like a FAILED fiber.
                state: str | None = None
                try:
                    self._run(self._plug(name, running_module, running_ir))
                    fiber = driver.fibers.get(name)
                    state = (driver.FiberState(fiber.state).name
                             if fiber is not None else None)
                except Exception as exc:  # noqa: BLE001 — failed re-boot is residue
                    state = f"error: {type(exc).__name__}: {exc}"
                rolled.append(self._restore_entry(name, state))
        driver.ir = self.ir = running_ir
        self._run(driver._flush())
        return rolled

    def apply(self, artifact: dict) -> dict:
        """Execute a `revl plan -o` artifact against this live composition.

        Refuses on drift; verifies each step's effect against the plan's
        prediction; on any failure rolls the applied prefix back by derived
        LIFO inverses and proves no residue. See docs/apply.md.
        """
        from .. import apply as apply_mod  # noqa: PLC0415 — lazy, no cordis

        apply_mod.validate_artifact(artifact)
        driver = self._require()

        # (a) drift — the composition may have moved since the plan was computed
        diff = apply_mod.drift(artifact["basis"], self._live_fingerprint())
        if diff is not None:
            raise SessionError(apply_mod.render_drift(diff))

        running_ir = self.ir
        resulting_ir = artifact["resultingIR"]
        operations = artifact["operations"]

        # issue #3534: at apply, the rows of the RESULTING composition are
        # re-checked against the REPLACEMENT's declared config (and the
        # session's host table folded in), before anything is torn down. A
        # row or host value the new schema no longer admits refuses here,
        # naming the row, the field and the declared type.
        from ..composition import check_resulting_rows  # noqa: PLC0415
        from ..errors import RevlError  # noqa: PLC0415
        try:
            _configure_rows_from_host(resulting_ir, self.config)
            check_resulting_rows(resulting_ir, "<apply>")
        except RevlError as error:
            return {
                "applied": False,
                "failedAt": None,
                "reason": f"config check at apply: {error}",
                "steps": [],
                "rolledBack": False,
                "noResidue": True,  # nothing was applied, so nothing to roll back
                "registry": {"baseline": driver.root.registry.size,
                             "afterRollback": driver.root.registry.size},
                "state": self.state(drain=True),
            }

        registry_baseline = driver.root.registry.size
        result_module = self._emit_or_refuse(driver, resulting_ir)
        running_module = (self._emit_or_refuse(driver, running_ir)
                          if any(o["op"] == "dispose" for o in operations) else None)
        # the driver now reflects the resulting composition so its namespace
        # sees the keys under change; a rollback restores this to `running_ir`.
        driver.ir = self.ir = resulting_ir

        applied: list[dict] = []
        steps: list[dict] = []
        current: dict | None = None
        reason: str | None = None
        try:
            for op in operations:
                current = op
                observed = self._apply_one(op, result_module)
                applied.append(op)
                steps.append({"op": op["op"], "name": op["name"],
                              "state": observed.get("state"),
                              "providedKeys": observed.get("providedKeys")})
                mismatch = apply_mod.verify_step(op, observed)
                if mismatch is not None:
                    reason = mismatch
                    break
            else:
                current = None
                reason = apply_mod.verify_final(
                    artifact, self._live_fingerprint(), self._provided_keys())
        except Exception as error:  # noqa: BLE001 — any failure triggers rollback
            reason = f"{type(error).__name__}: {error}"

        if reason is not None:
            rolled = self._rollback_apply(applied, running_module, running_ir)
            residue_ok = (
                driver.root.registry.size == registry_baseline
                and apply_mod._canon(self._live_fingerprint())
                == apply_mod._canon(artifact["basis"]))
            return {
                "applied": False,
                "failedAt": (current or {}).get("name"),
                "reason": reason,
                "steps": steps,
                "rolledBack": rolled,
                "noResidue": residue_ok,
                "registry": {"baseline": registry_baseline,
                             "afterRollback": driver.root.registry.size},
                "state": self.state(drain=True),
            }

        self.previous = None  # a completed apply is not a swap to roll back to
        # issue #3614: the resulting composition is what runs now.
        self._module = result_module
        # A completed apply is a new admitted generation, and its disclosure
        # provenance is the RESULTING composition: the live call/act ticket
        # reads `SESSION.origin`, so a body the apply installed or changed has
        # to be visible there (#2676). The pre-apply origin describes sources
        # that no longer run, so it is replaced rather than carried whole.
        self.origin = _applied_generation_origin(
            self.origin, running_ir, resulting_ir,
            authored_host_bodies=artifact.get("authoredHostBodies"))
        # an apply is an admitted change, so it is a generation in the history
        # (item 65). It was executed from a plan *artifact* (an IR, not sources),
        # so it has no source origin to re-admit its result: the entry snapshots
        # to None, which means an undo *to* this generation is refused honestly
        # rather than rehydrated. Undoing *past* it (to an earlier source-backed
        # generation) still works, and its boundary crossings are enumerated.
        self._seal_generation()
        self._generation += 1
        self._slo_begin_generation()
        self._record_generation(readmittable=False)
        return {
            "applied": True,
            "steps": steps,
            "resulting": artifact["resulting"]["components"],
            "state": self.state(drain=True),
        }

    # -- persistence (docs/persistence.md) ---------------------------------

    def snapshot(self) -> dict:
        """`{sources, manifest, meta}` for the live composition — the inputs
        needed to *re-admit* it, not a dump of runtime objects."""
        from .persist import snapshot as _snapshot  # noqa: PLC0415 — lazy

        return _snapshot(self)

    def restore(self, snap: dict, profile=None,
                report: dict | None = None, *,
                gate_reads: dict[str, str] | None = None,
                agent_supplied: bool = False,
                compile_profile=None) -> dict:
        """Re-admit a snapshot into this (empty) session by replaying
        admission — compile through the gate, then boot. A component the
        current checker rejects fails loudly and loads nothing. `profile` is
        the authoring trust the snapshot's text compiles under (`None` for the
        operator's own snapshot). `gate_reads` refuses a boot compile whose
        disk reads differ from the operator gate's, and `agent_supplied`
        makes the `meta.components` check unconditional
        (`persist.restore`)."""
        from .persist import restore as _restore  # noqa: PLC0415 — lazy

        return _restore(self, snap, profile=profile, report=report,
                        gate_reads=gate_reads, agent_supplied=agent_supplied,
                        compile_profile=compile_profile)

    def rehold_compensation_residue(self, *answers) -> None:
        """Put back the `compensationResidue` of answers a caller does not
        return to its client (issue #3381). A swap or rollback answer drains
        the driver's records into itself; a caller that discards that answer
        hands its records back here, so the next answer or the boundary report
        names them and none is lost."""
        held = getattr(self._driver, "_compensation_residue", None)
        if held is None:
            return
        for answer in answers:
            if isinstance(answer, dict):
                held.extend(answer.get("compensationResidue") or ())

    @_one_turn
    def unload(self) -> dict:
        """Tear down and report the residue checks — R4 from inside the
        protocol, so an agent can prove its component leaves nothing.

        Under a session owner (item 245), a plain unload is the IMPLICIT
        terminal commit (the pre-245 "a clean unload IS the commit"): the
        witnessed mutations discharge and the discharge record is written, unless
        a frame was marked aborting (an in-process `Frame.abort()`), in which case
        the inverses replay and no discharge record is written. This preserves
        every existing witnessed-runtime test. The explicit `commit`/`abort`
        verbs are the audited, WAL-marked path; unload is the quiet default."""
        driver = self._require()
        owner = self._owner
        aborting = owner is not None and any(
            getattr(f, "_aborting", False) for f in owner._registry)
        if owner is not None:
            owner._verdict = "abort" if aborting else "commit"
            if aborting:
                owner._queue = []   # DROP: an unload that reverts drops the queue
        self._run(driver._dispose_all(self.ir))
        if owner is not None and not aborting:
            owner.finalize_commit()   # the consolidated commit proof
        elif owner is not None:
            # item 247 second-pass (F3, data loss): an aborting unload must
            # REPLAY the escrow, exactly as `Session.abort` does. The
            # not-aborting branch discharges via `finalize_commit`; the aborting
            # branch previously did NEITHER, so an escrowed entry (a mid-session
            # -withdrawn component's witnessed mutation) was dropped un-reverted
            # and no `aborted` WAL completion record was written. `_dispose_all`
            # above already replayed the live frames' inverses (their frames are
            # `_aborting` and the verdict is `abort`). Mark the ESCROWED frames
            # aborting too, exactly as `begin_abort` does before an explicit
            # abort: their `_owner` is the dead predecessor generation's owner
            # whose verdict never settled, so without this `_hold_for_session`
            # would re-hold the entry (frame still `_holding`, dead owner still
            # pending) and `finalize_abort` would skip the replay. Then
            # `finalize_abort` replays the escrowed entries (LIFO, in its two
            # phases) and writes the `aborted` record naming every seq that ran.
            for entry in owner._escrow:
                entry.frame.abort()
            owner.finalize_abort()
        residue = self._surface_compensation_residue(owner)
        report = self._teardown_report(driver, residue)
        self._reset()
        return {"unloaded": True, "compensationResidue": residue, **report}

    # -- awaitable teardown from an async host (roadmap item 524) -----------

    async def aclose(self) -> dict:
        """Awaitable teardown callable from the OWNING running event loop.

        The synchronous `unload`/`abort`/`commit_confirm` verbs drive the
        session's own loop through `_run` (`run_until_complete`). A host that is
        already inside its own running loop cannot call them: asyncio refuses to
        run a second loop on the same thread ("Cannot run the event loop while
        another loop is running"), so the consumer conservatively retains the
        Session rather than risk a half-torn-down composition. `aclose` is the
        supported async route: it offloads the loop-bound disposal to a worker
        thread and awaits it, so the host loop is never blocked on a nested
        `run_until_complete`.

        It preserves the documented default: like `unload`, a plain close is the
        IMPLICIT terminal commit (witnessed mutations discharge), unless a frame
        was marked aborting in-process, in which case the inverses replay and no
        discharge record is written. It introduces no automatic abort, retry or
        recovery.

        The result is a structured settlement that keeps the four states the
        host must tell apart distinct (never collapsing a caught cleanup error
        into a verified success):

          * ``requestedVerdict`` — ``commit`` or ``abort``, the intent;
          * ``disposal`` — whether the owned disposers were ``invoked``,
            ``returned`` (ran to completion), ``failed`` (raised), or
            ``cancelled`` (a disposer itself cancelled);
          * ``nativeCleanupComplete`` — the native disposal returned;
          * ``settled`` — PHYSICAL settlement: cleanup returned AND the R4
            residue checks pass;
          * ``releaseOwnership`` — the host may drop its pool/root reservations;
            false whenever anything is unresolved, so ambiguous failure retains
            ownership rather than releasing it;
          * ``unresolved`` — what is still owed, so the host can retain.

        Concurrency: the first call retains its in-flight attempt on the
        Session; a duplicate caller, or a caller that arrives after an earlier
        awaiter was cancelled, JOINS that same attempt rather than launching a
        competing teardown or a second pool release. The retained attempt is
        shielded, so cancelling a waiter never cancels the physical cleanup.
        Scope is this Session's own driver and loop only — closing one Session
        neither stops nor freezes an unrelated one.
        """
        # Join a retained attempt (in-flight, or already-settled → idempotent).
        # No `await` between this read and the assignment in `_arm_teardown`, so
        # on a single loop two callers cannot both miss it and both start a
        # teardown.
        existing = self._teardown_future
        if existing is not None:
            return await asyncio.shield(existing)
        # Pre-effect guards: refuse BEFORE any terminal effect begins.
        self._refuse_if_halted("aclose")           # item 443: dead, use recover
        self._require()                            # nothing loaded / frozen

        # Implicit terminal commit (or in-process abort) — the async twin of
        # `unload`, unchanged by items 625/628. The prepare below sets the
        # verdict from the in-process abort bit; the finalize discharges (commit)
        # or replays the escrow (abort) exactly as `unload` does.
        owner = self._owner
        aborting = owner is not None and any(
            getattr(f, "_aborting", False) for f in owner._registry)

        def _prepare() -> None:
            if owner is not None:
                owner._verdict = "abort" if aborting else "commit"
                if aborting:
                    owner._queue = []   # a close that reverts drops the queue

        def _finalize() -> dict:
            if owner is not None and not aborting:
                owner.finalize_commit()             # consolidated commit proof
            elif owner is not None:
                for entry in owner._escrow:          # aborting: replay the escrow
                    entry.frame.abort()
                owner.finalize_abort()
            return {"unloaded": True}

        return await self._arm_teardown(
            "aclose", verdict=("abort" if aborting else "commit"),
            aborting=aborting, prepare=_prepare, finalize=_finalize,
            shared_loop_hint=(
                "Load the session on its own loop (the default), or use the "
                "synchronous `unload` from outside the running loop."))

    async def aabort(self) -> dict:
        """Awaitable AUDITED abort (item 625) — the async twin of `abort`,
        callable from the OWNING running event loop. Marks every live frame
        aborting and drops the deferral queue BEFORE any teardown (the pre-effect
        prepare, on the host loop), offloads the inverse replay to the session's
        own loop on a worker thread, then writes the `aborted` completion record
        and closes the WAL. The implicit-commit default of `aclose` is untouched:
        this is the explicit, WAL-marked verdict path. It reuses the one retained
        attempt, so a cancelled/duplicate caller joins rather than re-aborting."""
        existing = self._teardown_future
        if existing is not None:
            return await asyncio.shield(existing)
        self._refuse_if_halted("aabort")
        self._require()
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to abort")
        dropped = {"n": 0}

        def _prepare() -> None:
            dropped["n"] = len(owner._queue)
            owner.begin_abort()   # mark frames aborting + drop queue (zero cost)

        def _finalize() -> dict:
            result = owner.finalize_abort()   # `aborted` record (+ escrow Phase 2)
            self._close_wal()
            return {"aborted": True, "replayed": result["replayed"],
                    "droppedDeferred": dropped["n"]}

        return await self._arm_teardown(
            "aabort", verdict="abort", aborting=True,
            prepare=_prepare, finalize=_finalize)

    async def acommit_confirm(self, manifest_hash: str) -> dict:
        """Awaitable AUDITED commit-confirm (item 625) — the async twin of
        `commit_confirm`. Recomputes the manifest hash and REFUSES a stale/changed
        review token BEFORE any terminal effect (the host may re-enumerate with
        `commit()`); on a match it writes `commit-approved` and flushes the queue
        FIFO on the host loop, offloads the frame discharge to the session's own
        loop, then writes the ONE discharge record and `activation-complete`. The
        durable order — `commit-approved`, `flushed`*, `discharge`,
        `activation-complete` — is byte-identical to the synchronous path."""
        existing = self._teardown_future
        if existing is not None:
            return await asyncio.shield(existing)
        self._refuse_if_halted("acommit_confirm")
        driver = self._require()
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to commit")
        # Refuse the shared-loop shape BEFORE `approve` writes any WAL record, so
        # an unsupported ownership shape costs zero terminal effect.
        self._require_distinct_loop("acommit_confirm")
        # Pre-effect guard: `approve` recomputes the hash and RAISES before it
        # writes `commit-approved`, so a stale token refuses with zero terminal
        # effect and no retained attempt — the host stays loaded and may
        # re-enumerate. This runs on the host loop (pure bookkeeping + WAL).
        try:
            flush = owner.approve(manifest_hash)   # commit-approved + flush FIFO
        except driver.runtime.SessionCommitError as exc:
            return {"committed": False, "refused": True, "reason": str(exc),
                    "manifest": owner.manifest()}
        prompts = dict(owner.prompts)

        def _finalize() -> dict:
            discharged = owner.finalize_commit()   # one discharge record
            self._commit_wal(driver)               # activation-complete + close
            return {"committed": True, "flushed": flush["fired"],
                    "flushResidue": flush["flushResidue"],
                    "discharged": discharged, "prompts": prompts}

        return await self._arm_teardown(
            "acommit_confirm", verdict="commit", aborting=False,
            prepare=None, finalize=_finalize)

    async def aconfirm_verdict(self, token: str) -> dict:
        """Awaitable exact-state review-confirm (item 625) — the async twin of
        `confirm_verdict`. Recomputes the abort review token against the CURRENT
        state and REFUSES a drifted/stale token BEFORE any terminal effect (the
        host must look again). On an exact match it enacts the audited abort via
        `aabort`, so the offload seam and one-retained-attempt semantics hold."""
        self._require()
        self._refuse_if_halted("aconfirm_verdict")
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to abort")
        prefix = "revl-verdict:"
        rest = token[len(prefix):] if token.startswith(prefix) else ""
        verdict, _, _core = rest.partition(":")
        if verdict != "abort":
            raise SessionError(
                f"unrecognized verdict token {token!r} — obtain one from "
                "`prepare_verdict('abort')` (item 483/625)")
        current = owner.verdict_review_token(self._generation, verdict)
        if token != current:
            snapshot = owner.witness_snapshot(self._generation)
            return {"confirmed": False, "refused": True,
                    "reason": "stale verdict token — the session generation or "
                              "an outstanding witness identity/revision changed "
                              "since the review, so the confirm is refused "
                              "(item 483/625)",
                    "review": {"token": current,
                               "snapshot": snapshot.to_dict()}}
        return await self.aabort()

    async def _arm_teardown(self, verb: str, *, verdict: str, aborting: bool,
                            prepare, finalize,
                            shared_loop_hint: str | None = None) -> dict:
        """The shared awaitable-teardown seam behind `aclose`/`aabort`/
        `acommit_confirm` (items 524/625/628).

        Refuses the shared-loop shape BEFORE any terminal effect, runs the
        verb's pre-effect `prepare` on the host loop, then retains ONE offloaded
        attempt (shielded, joined by duplicate/re-entrant callers) that drives the
        owned disposal on the session's own loop from a worker thread and settles
        with `finalize`. The caller has already joined an existing attempt and
        run its own pre-approve guard where applicable."""
        running = self._require_distinct_loop(verb, shared_loop_hint)
        if prepare is not None:
            prepare()
        fut = asyncio.ensure_future(
            self._teardown_offloaded(self._require(), running, verdict=verdict,
                                     aborting=aborting, finalize=finalize))
        self._teardown_future = fut
        return await asyncio.shield(fut)

    def _require_distinct_loop(self, verb: str,
                               hint: str | None = None):
        """Refuse the shared-loop ownership shape BEFORE any terminal effect
        (items 524/625 scenario 6), returning the caller's running loop.

        The session's runtime work is bound to its own loop; if that IS the
        caller's running loop, offloading its `run_until_complete` to a thread
        would double-drive one loop and disposing inline would need a nested one.
        Neither is a supported ownership shape — refuse so the host keeps its
        resources rather than discovering it after teardown has started."""
        running = asyncio.get_running_loop()
        if self._loop is running:
            raise SessionError(
                f"`{verb}` cannot tear down a session whose runtime loop is the "
                "caller's own running loop: the owned-resource settlement "
                "contract needs the session to own a loop distinct from the "
                f"host's. {hint or ''}".rstrip())
        return running

    async def _teardown_offloaded(self, driver, host_loop, *, verdict: str,
                                  aborting: bool, finalize) -> dict:
        """The retained teardown attempt (items 524/628): drive the owned
        disposal on the session's own loop from a worker thread WITH a settlement
        ledger, then settle with the verb's `finalize`. Runs exactly once per
        attempt; joined, never duplicated."""
        owner = self._owner

        # Distinguish invocation / return / failure / cancellation of the owned
        # disposers. The worker thread NEVER re-raises: a caught cleanup fault
        # must not read back as a verified success, so it is recorded and the
        # settlement below withholds `settled`/`releaseOwnership`. The ledger
        # (item 628) captures each ORIGINAL disposer's outcome so a failure names
        # the exact resource rather than losing it to the pre-`await` pop.
        disposal = {"invoked": True, "returned": False,
                    "failed": None, "cancelled": False}
        ledger: list = []
        # item 628 (residual): a re-arm carried the prior attempt's unresolved
        # ownership forward. PRE-SEED this attempt's ledger with each still-owed
        # original resource, recording its PRIOR outcome/error so the failed/
        # unknown evidence survives the re-arm. `_dispose_all` re-targets the
        # retained ORIGINAL disposer (or the still-live provider) and overwrites
        # the outcome with the re-attempt's honest result; a resource whose
        # original object is gone and cannot be re-driven keeps its carried
        # evidence instead of reading `absent`.
        carried = self._carried_unresolved
        if carried is not None:
            owed = set(carried.get("unresolved", {}).get("ownedResources", ()))
            for r in carried.get("resources", ()):
                if r.get("component") in owed:
                    seed = dict(r)
                    seed["priorOutcome"] = r.get("outcome")
                    if r.get("error") is not None:
                        seed["priorError"] = r["error"]
                    ledger.append(seed)

        def _drive() -> None:
            driver._settlement_ledger = ledger
            try:
                # issue #3380: the worker thread takes the process's session
                # turn like any other drive; a refusal or a timeout is recorded
                # as the attempt's failure below, never read as a release.
                with _SessionTurn(self):
                    self._own_host_trace()         # issue #1859
                    self._loop.run_until_complete(driver._dispose_all(self.ir))
                disposal["returned"] = True
            except asyncio.CancelledError:
                disposal["cancelled"] = True
            except BaseException as exc:  # noqa: BLE001 — honest failure surface
                disposal["failed"] = f"{type(exc).__name__}: {exc}"
            finally:
                driver._settlement_ledger = None

        # issue #3380: the runtime's session owner and trace are context-local,
        # and an executor thread starts with none; carry this context over.
        await host_loop.run_in_executor(
            None, contextvars.copy_context().run, _drive)
        result = self._settlement(driver, owner, aborting, disposal, ledger,
                                  verdict=verdict, finalize=finalize)
        self._teardown_settlement = result
        # the carried evidence has been folded into this settlement's ledger; the
        # fresh result is now authoritative (a clean re-attempt releases; a
        # still-owed one retains its own unresolved inventory).
        self._carried_unresolved = None
        return result

    def _settlement(self, driver, owner, aborting: bool, disposal: dict,
                    ledger: list, *, verdict: str, finalize) -> dict:
        """Build the item-524/625/628 settlement from a finished disposal
        attempt. Runs on the host loop (pure Python); only reached once the
        offloaded disposal has returned control.

        The settlement ties authoritative release to the ORIGINAL provisions/
        disposers (the ledger), not to post-disposal structural counters, and
        RETAINS the composition (no `_reset`) whenever anything is unresolved so
        the host can inspect what remains owned before deciding."""
        resources = [dict(r) for r in ledger]
        # what the ledger says is still owned: reached-but-failed, reached-but-
        # unreturned (a cancelled disposer), or never-reached (unattempted).
        owned = sorted(r["component"] for r in resources
                       if r["outcome"] in ("owned", "attempted", "failed"))

        if not disposal["returned"]:
            # Native cleanup did not complete: expose the unresolved/failure
            # state, DO NOT finalize the verdict, DO NOT reset — the host keeps
            # its pools/root reservations. A retained-but-failed attempt stays
            # readable; the composition is still loaded for the host to inspect,
            # strand, or re-arm deliberately. When the aggregate disposal was
            # replaced wholesale (no ledger recorded), fall back to the live
            # `fibers` for a best-effort inventory.
            return {
                "closed": False,
                "requestedVerdict": verdict,
                "disposal": dict(disposal),
                "resources": resources,
                "nativeCleanupComplete": False,
                "settled": False,
                "releaseOwnership": False,
                "unresolved": {
                    "reason": ("disposal cancelled" if disposal["cancelled"]
                               else "disposal failed"),
                    "error": disposal["failed"],
                    "ownedResources": owned or sorted(driver.fibers),
                    "liveComponents": sorted(driver.fibers),
                },
            }

        # Native cleanup returned: finalize the verdict (the verb's terminal
        # record), then run the R4 residue checks and the per-resource ledger.
        extra = finalize() or {}
        residue = self._surface_compensation_residue(owner)
        report = self._teardown_report(driver, residue)
        failed = [r["component"] for r in resources if r["outcome"] == "failed"]
        unattempted = [r["component"] for r in resources
                       if r["outcome"] in ("owned", "attempted")]
        # R4 alone: the compensation check is reported separately below
        r4_clean = all(v for k, v in report["checks"].items()
                       if k != "compensations")
        # `settled` is PHYSICAL settlement: the aggregate returned, every original
        # disposer that was reached returned, and R4 passes. A logged fault on a
        # single original resource withholds it even though the aggregate returned.
        settled = r4_clean and not failed and not unattempted
        # Release ownership ONLY on a provably clean settlement: any owed
        # compensation residue, failed R4 check, or unreturned original resource
        # keeps the flag false, so the host retains rather than releases on
        # ambiguity. `closed`/`settled` alone never imply safe release (item 628).
        release = settled and not residue
        unresolved_checks = {k: v for k, v in report["checks"].items() if not v}
        result = {
            "closed": True,
            "requestedVerdict": verdict,
            "disposal": dict(disposal),
            "resources": resources,
            "nativeCleanupComplete": True,
            "settled": settled,
            "releaseOwnership": release,
            "unresolved": {
                "compensationResidue": residue,
                "checks": unresolved_checks,
                "ownedResources": sorted(set(failed) | set(unattempted)),
            },
            "compensationResidue": residue,
            **report,
            **extra,
        }
        if release:
            # Provably clean: drop the composition so `loaded` is False and the
            # driver/owner are released, exactly as the synchronous verbs do.
            self._reset()
        # else: RETAIN — the composition stays loaded and the retained attempt
        # stays cached so `teardown_disposition` can read the unresolved ownership
        # and the host can `rearm_teardown` (re-attempt) or `strand_teardown`.
        return result

    # -- item 628: inspect + explicit failure-disposition of a retained attempt

    def teardown_disposition(self) -> dict:
        """Read the retained awaitable-teardown attempt's disposition WITHOUT any
        effect (item 628), so an async consumer can determine whether original
        roots/pools remain owned rather than reconstructing ownership from post-
        disposal structural counters.

        ``attempt`` is ``none`` (never armed), ``in-flight`` (still running),
        ``released`` (settled clean, ownership dropped), or ``unresolved``
        (settled with something still owed); ``settlement`` is the cached result
        (with its per-resource ``resources`` ledger and ``unresolved`` ownership)
        once the attempt has finished."""
        fut = self._teardown_future
        if fut is None:
            # item 628 (residual): a re-armed-but-not-yet-re-driven attempt still
            # owns its carried unresolved evidence — report it rather than
            # reading `none` and losing the original identity between the re-arm
            # and the next `aclose`.
            if self._carried_unresolved is not None:
                return {"attempt": "rearmed",
                        "settlement": self._carried_unresolved}
            return {"attempt": "none", "settlement": None}
        if not fut.done():
            return {"attempt": "in-flight", "settlement": None}
        settlement = self._teardown_settlement
        released = bool((settlement or {}).get("releaseOwnership"))
        return {"attempt": "released" if released else "unresolved",
                "settlement": settlement}

    def rearm_teardown(self) -> dict:
        """Explicit re-arm of a FINISHED-but-unresolved teardown attempt so a
        fresh `aclose`/`aabort`/`acommit_confirm` may RE-ATTEMPT the owned
        disposal (item 628). This is the deliberate, host-driven re-attempt the
        design defers to an explicit re-arm: there is NO automatic retry and NO
        detached-task adoption. Refuses an in-flight attempt, a cleanly released
        one (nothing owed), or the absence of any attempt."""
        fut = self._teardown_future
        if fut is None:
            raise SessionError(
                "no retained teardown attempt to re-arm (item 628)")
        if not fut.done():
            raise SessionError(
                "the retained teardown attempt is still in flight — await it "
                "before re-arming (item 628)")
        settlement = self._teardown_settlement or {}
        if settlement.get("releaseOwnership"):
            raise SessionError(
                "the retained teardown released ownership cleanly — there is "
                "nothing to re-arm (item 628)")
        prior = self._teardown_settlement
        self._teardown_future = None
        self._teardown_settlement = None
        # item 628 (residual): CARRY the prior unresolved evidence forward rather
        # than erasing it. The next `aclose`/`aabort`/`acommit_confirm` pre-seeds
        # its ledger from this (so each original resource's prior outcome/error
        # survives the re-arm), the retained ORIGINAL disposers on the driver let
        # that attempt re-target the SAME resource, and `teardown_disposition`
        # keeps reporting the retained ownership until that attempt settles.
        self._carried_unresolved = prior
        return {"rearmed": True, "priorSettlement": prior}

    def strand_teardown(self) -> dict:
        """Explicit TERMINAL failure-disposition of a retained-but-unresolved
        teardown attempt (item 628): ACCEPT the unresolved ownership as STRANDED
        — owed, not released, held until the process exits or `revl recover`
        runs — drop the composition, and clear the attempt. No detached-task
        adoption, no retry; the host has decided to stop trying. Refuses an
        in-flight attempt or a cleanly released one."""
        fut = self._teardown_future
        if fut is None:
            raise SessionError(
                "no retained teardown attempt to strand (item 628)")
        if not fut.done():
            raise SessionError(
                "the retained teardown attempt is still in flight — await it "
                "before stranding (item 628)")
        settlement = self._teardown_settlement or {}
        if settlement.get("releaseOwnership"):
            raise SessionError(
                "the retained teardown released ownership cleanly — there is "
                "nothing to strand (item 628)")
        unresolved = settlement.get("unresolved")
        if self._driver is not None:
            self._reset()   # drop the Python composition; native roots stay owed
        self._teardown_future = None
        self._teardown_settlement = None
        return {"stranded": True, "unresolved": unresolved}

    # -- the session commit protocol (roadmap item 245) --------------------

    def commit(self) -> dict:
        """Enumerate the commit manifest — step 1 of the two-step, hash-bound
        commit (docs/design/245-session-commit.md, Decision 4). Returns the
        manifest whose `summary` is the human's one-line prompt and whose `hash`
        binds the gate target (the deferral queue, the discharge escrow, the live
        registry). Nothing crosses yet; call `commit_confirm(hash)` to flush."""
        self._require()
        if self._owner is None:
            raise SessionError("no session owner is registered — nothing to commit")
        manifest = self._owner.manifest()
        if self._actions:
            # issue #1708: every action `act` took this session, by outcome. The
            # hash binds the gate target, not this list, so it is unchanged
            manifest["actions"] = [dict(a) for a in self._actions]
        return manifest

    @_one_turn
    def commit_confirm(self, manifest_hash: str) -> dict:
        """Execute the approved commit — step 2 (Decision 3/4). The durable
        record order is exactly: `commit-approved`, then each `flushed`, then the
        one `discharge`, then `activation-complete`. If the queue or the live
        composition drifted since enumeration the recomputed hash mismatches and
        the confirm is REFUSED with a fresh manifest — what fires is exactly what
        was approved, never a superset."""
        driver = self._require()
        self._refuse_if_halted("commit_confirm")   # item 443
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to commit")
        try:
            flush = owner.approve(manifest_hash)   # commit-approved + flush FIFO
        except driver.runtime.SessionCommitError as exc:
            return {"committed": False, "refused": True, "reason": str(exc),
                    "manifest": owner.manifest()}
        # dispose the live frames: verdict is 'commit' and none is aborting, so
        # each discharges (mutation persists, witness GC'd), per-frame discharge
        # record suppressed — the owner writes the ONE consolidated one next.
        self._run(driver._dispose_all(self.ir))
        discharged = owner.finalize_commit()       # one discharge record
        self._commit_wal(driver)                   # activation-complete + close
        residue = self._surface_compensation_residue(owner)
        report = self._teardown_report(driver, residue)
        prompts = dict(owner.prompts)
        self._reset()
        return {"committed": True, "flushed": flush["fired"],
                "flushResidue": flush["flushResidue"], "discharged": discharged,
                "prompts": prompts, "compensationResidue": residue, **report}

    @_one_turn
    def abort(self) -> dict:
        """Abort the session (Decision 5): mark every live frame aborting BEFORE
        any teardown starts, drop the deferral queue (zero cost, zero crossings),
        replay the witnessed inverses, and write the `aborted` completion record.
        A session that only ever used classes (a) and (b) aborts to a provably
        clean world."""
        driver = self._require()
        self._refuse_if_halted("abort")   # item 443
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to abort")
        dropped = len(owner._queue)
        owner.begin_abort()                        # mark frames abort, drop queue
        self._run(driver._dispose_all(self.ir))    # replay inverses (+ Phase 2)
        result = owner.finalize_abort()            # aborted record (+ escrow Phase 2)
        self._close_wal()
        residue = self._surface_compensation_residue(owner)
        self._loop_axes.record_abort(residue)      # issue #1738
        report = self._teardown_report(driver, residue)
        prompts = dict(owner.prompts)
        self._reset()
        return {"aborted": True, "replayed": result["replayed"],
                "droppedDeferred": dropped, "prompts": prompts,
                "compensationResidue": residue, **report}

    # -- item 485/483: witness inspection + exact-state verdict review -----

    def witness_snapshot(self, trusted: bool = False):
        """A supported, read-only, IMMUTABLE, BOUNDED snapshot of the live
        witnessed filesystem effects (item 485). This replaces the harness
        reaching through `session._owner`, a frame `_registry` and
        `_transactional` — runtime internals with no stability contract.

        Returns a `runtime.WitnessSnapshot`: a stable session/generation
        identity, the ordered effects distinguishing live / escrowed / settled,
        each with a stable id and a revision digest, and an opaque snapshot
        token. `trusted` gates the sensitive witness PREIMAGE — an untrusted
        caller sees identities and digests, never the preimage."""
        self._require()
        if self._owner is None:
            raise SessionError(
                "no session owner is registered — nothing to inspect")
        return self._owner.witness_snapshot(self._generation, trusted=trusted)

    def prepare_verdict(self, verdict: str) -> VerdictReview:
        """Step 1 of the exact-state verdict protocol (item 483) — the abort
        analogue of `commit`. Enumerates a review whose `token` binds the session
        GENERATION and the EXACT outstanding witness identities/revisions (not a
        count and frame names), so `confirm_verdict` refuses if the state drifts.
        Nothing is torn down here.

        This slice supports `verdict="abort"`; `commit` keeps its own hash-bound
        two-step (`commit` -> `commit_confirm`)."""
        self._require()
        self._refuse_if_halted("prepare_verdict")
        if verdict != "abort":
            raise SessionError(
                f"prepare_verdict supports 'abort' in this slice, not "
                f"{verdict!r} — use `commit` -> `commit_confirm` for commit "
                "(item 483)")
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to abort")
        snapshot = owner.witness_snapshot(self._generation)
        token = owner.verdict_review_token(self._generation, verdict)
        outstanding = [e for e in snapshot.effects if e.status != "settled"]
        # issue #623: an accurate call-outcome inventory over the enumerated
        # effects, tallied from the receipts/outcomes the guarded witnessed
        # writes bound onto their witnesses — never a parallel reconstruction.
        # success / failed / unknown / unattempted are distinguished; a legacy
        # witnessed effect that bound no outcome is counted separately as
        # `unrecorded` rather than being force-fit into one of the four.
        outcomes = {k: 0 for k in
                    ("success", "failed", "unknown", "unattempted")}
        unrecorded = 0
        receipts_bound = 0
        for e in snapshot.effects:
            if e.outcome in outcomes:
                outcomes[e.outcome] += 1
            else:
                unrecorded += 1
            if e.receipt is not None:
                receipts_bound += 1
        summary = {
            "verdict": verdict,
            "session": snapshot.session,
            "generation": snapshot.generation,
            "outstanding": len(outstanding),
            "live": sum(1 for e in outstanding if e.status == "live"),
            "escrowed": sum(1 for e in outstanding if e.status == "escrowed"),
            "droppedDeferred": len(owner._queue),
            "effects": [e.to_dict() for e in snapshot.effects],
            # issue #623: bound original-receipt provenance + partial-call
            # inventory, consumed from the effects rather than rebuilt.
            "receiptsBound": receipts_bound,
            "outcomes": dict(outcomes, unrecorded=unrecorded),
        }
        return VerdictReview(verdict=verdict, token=token, summary=summary,
                             snapshot=snapshot)

    def confirm_verdict(self, token: str) -> dict:
        """Step 2 of the exact-state verdict protocol (item 483). Recomputes the
        review token against the CURRENT state; if the generation or any
        outstanding witness identity/revision drifted since `prepare_verdict`,
        the confirm is REFUSED with a fresh review — never silently adopting the
        changed state. On an exact match it enacts the verdict (abort)."""
        self._require()
        self._refuse_if_halted("confirm_verdict")
        owner = self._owner
        if owner is None:
            raise SessionError("no session owner is registered — nothing to abort")
        prefix = "revl-verdict:"
        rest = token[len(prefix):] if token.startswith(prefix) else ""
        verdict, _, _core = rest.partition(":")
        if verdict != "abort":
            raise SessionError(
                f"unrecognized verdict token {token!r} — obtain one from "
                "`prepare_verdict('abort')` (item 483)")
        current = owner.verdict_review_token(self._generation, verdict)
        if token != current:
            # drift: another witnessed call, a swap, or a changed witness
            # preimage since the review. Refuse, hand back a fresh review — the
            # caller must look again, never confirm a state it did not see.
            snapshot = owner.witness_snapshot(self._generation)
            return {"confirmed": False, "refused": True,
                    "reason": "stale verdict token — the session generation or "
                              "an outstanding witness identity/revision changed "
                              "since the review, so the confirm is refused "
                              "(item 483)",
                    "review": {"token": current,
                               "snapshot": snapshot.to_dict()}}
        return self.abort()

    def estop(self, reason: str = "operator halt",
              operator: str | None = None) -> dict:
        """E-STOP the session (item 443, docs/design/443-estop.md).

        This is NOT `abort` with a shorter name. `abort` is a verdict on the
        work: it drops the queue, replays every witnessed inverse LIFO in two
        phases, and proves a clean world — a cooperative unwind whose cost is
        the whole teardown. `estop` is the operator's emergency: it stops
        dispatching NEW crossings immediately, runs NOTHING, and reports what
        was in flight.

        Its cost is a latch flip plus a walk of the live frames. It does not
        unwind, so it does not wait for two hundred brackets, a hung
        compensation or a Phase-2 budget. The price is stated rather than
        hidden: every registered entry is left STRANDED (owed, not discharged)
        and every acquired handle stays held until the process exits or
        `revl recover` runs. That trade is what the button is for.

        The session is dead afterwards. `call`, `swap`, `commit`,
        `commit_confirm`, `abort` and `load` refuse; `unload` still works and
        strands rather than unwinds (the process still has to drop its
        fibers); `estop_report` reads the inventory back.

        Issue #2991: the halt also closes the approval questions it strands. A
        pending question outliving the instance it was asked about is not a
        question anyone can still answer, so every open multi-party quorum is
        closed `revoked` and every pending single-party ticket is refused, each
        with a durable row (`quorum-revoked` / `ticket-revoked`) that
        `revl recover` reports as `revoked`, DISTINCT from `expired`: an expired
        question ran out of time and can be asked afresh, a revoked one was
        withdrawn by the operator. An approval that was already CONSUMED is not
        retroactively affected - it authorized its crossing before the halt, and
        the halt does not rewrite what already happened.

        The sweep runs AFTER the latch flips, so it can never widen the halt: it
        only closes what the halt already made unanswerable. Its failures are
        reported in `revocationErrors` rather than hidden, and never undo the
        halt. A crash between the latch and the sweep therefore leaves no
        revoked rows (docs/design/443-estop.md)."""
        driver = self._require()
        halt = driver.runtime.estop(reason, operator=operator or "unknown")
        self._halted = True
        sweep = self._revoke_pending_approvals(
            reason, operator or self._operator_token() or "estop")
        out = {"halted": True, **halt, "revokedApprovals": sweep["revoked"]}
        if sweep["errors"]:
            out["revocationErrors"] = sweep["errors"]
        return out

    def estop_report(self) -> dict:
        """The halt inventory, without touching the world (item 443).

        Two halves, both real: what the halt could NAME at the instant it
        engaged (witnessed mutations, compensations, acquired resources), and
        what the unwind has stranded since (an emitted bracket inverse is a
        bare closure in the disposer list, reachable only as it is handed
        over). Read it before deciding how to reconcile."""
        driver = self._require()
        halt = driver.runtime.estop_state()
        if halt is None:
            return {"halted": False, "residue": [], "clean": True}
        residue = driver.runtime.estop_residue()
        return {"halted": True, **halt, "residue": residue,
                # design 460 §6.3: the halt report lists the two-phase admissions
                # it stranded mid-commit by `decisionId`, so an operator halt names
                # the same decisions `revl recover` will classify — one ambiguity
                # vocabulary across the halt report and the forward-recovery scan.
                "unfinalizedDecisions": self._unfinalized_decisions(),
                # issue #2991: what the halt revoked. Read back off the durable
                # rows, so the halt report and `revl recover` name the same
                # tickets - and a `revoked` question is distinct from an
                # `expired` one (the reason and the outcome are both recorded).
                "revokedTickets": self._revoked_ticket_rows(),
                # an E-Stop is NEVER clean. R4 is a property of the abort path;
                # the halt violates it by design and says so.
                "clean": False}

    # -- issue #2991: the halt closes every pending approval question ---------

    def _revoke_pending_approvals(self, reason: str, by: str) -> dict:
        """Close every approval question the halt strands (issue #2991).

        Opens no new question and widens no authority: it closes the questions
        the halt already made unanswerable. A multi-party quorum is closed with
        `quorum-revoked`; a pending single-party asking is refused and writes
        one `ticket-revoked` row. A grant already CONSUMED is left exactly as it
        is: it authorized its crossing before the halt, and ownership of what
        already happened is not the E-Stop's to rewrite.

        Returns ``{"revoked": [...], "errors": [...]}``. One ticket's failure is
        recorded, not raised: the halt has already happened, and losing its
        report would be worse than losing one revocation row."""
        now = self._now_ms()
        revoked: list = []
        errors: list = []
        for ticket_hash, ticket in list(self._tickets.items()):
            try:
                rule = self._ticket_approval_shape(ticket)
            except SessionError as error:  # ambiguous rules: nothing to open
                errors.append({"hash": ticket_hash,
                               "error": f"SessionError: {error}"})
                continue
            try:
                # a rule that names ANY approver opens a decision graph
                # (`_open_quorum` runs for `require 1 of {a,b}` too), so the
                # split is "does a graph exist", never `is_quorum()`
                if rule is not None:
                    entry = self._revoke_open_quorum(ticket, reason, by, now)
                else:
                    entry = self._revoke_pending_single(ticket, reason, by, now)
            except Exception as error:  # noqa: BLE001 - the halt report survives
                errors.append({"hash": ticket_hash,
                               "error": f"{type(error).__name__}: {error}"})
                continue
            if entry is not None:
                revoked.append(entry)
        return {"revoked": revoked, "errors": errors}

    def _revoke_open_quorum(self, ticket: dict, reason: str, by: str,
                            now: int) -> dict | None:
        """Close the CURRENT round's decision graph as revoked, if it is still
        open to votes and not already past its deadline. A lapsed question is
        left to the expiry vocabulary: writing `revoked` over a timeout would
        retract the distinction the two outcomes exist to keep. It is closed
        with the ordinary `quorum-expired` row (`_lapse_quorum`, written once),
        so the durable log never holds a bare `quorum-open` that `revl recover`
        could read as neither revoked nor expired."""
        ticket_hash = ticket["hash"]
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        if record is None or record.get("outcome") is not None \
                or record.get("expiredAt") is not None:
            return None
        if record.get("expiresAt") is not None \
                and now > int(record["expiresAt"]):
            self._lapse_quorum(record)
            return None
        record["outcome"] = "revoked"
        record["resolvedAt"] = now
        self._record_quorum("quorum-revoked", {
            **self._quorum_binding(record), "by": by,
            "reason": str(reason or "").strip(),
            "proposer": record["proposer"],
            "counted": self._counted(record), "require": record["require"],
            # the halt withdraws the question, not one actor's votes; the votes
            # stay recorded and stop counting, exactly as a proposer revoke does
            "withdrewVotes": [],
            "estop": True, "at": now})
        return {"hash": ticket_hash, "component": ticket.get("component"),
                "candidateHash": ticket.get("candidateHash"),
                "kind": "quorum", "round": record.get("round"),
                "state": "revoked", "durableRecord": "quorum-revoked",
                "requestId": record.get("requestId")}

    def _revoke_pending_single(self, ticket: dict, reason: str, by: str,
                               now: int) -> dict | None:
        """Refuse every pending asking of a single-party ticket and write one
        durable `ticket-revoked` row for it.

        An unspent grant minted for one of the askings is withdrawn too, exactly
        as an operator's NO withdraws it (`_refuse_single_party_ticket`), so the
        ledger cannot carry a live yes whose question the halt just refused."""
        ticket_hash = ticket["hash"]
        pending = dict(self._ticket_pending_raisers.get(ticket_hash) or {})
        if not pending:
            return None
        withdrawn: list = []
        wal = self._approval_wal()
        for proposer in list(pending):
            entry = self._ledger_entry_for_ticket(ticket_hash, proposer)
            if entry is None or entry.get("consumed"):
                continue
            entry["consumed"] = True
            entry["revoked"] = True
            withdrawn.append(entry["requestId"])
            if wal is not None:
                wal.record_approval_revoked(entry["requestId"])
        round_ = self._ticket_rounds.get(ticket_hash, 1)
        self._ticket_refusals[ticket_hash] = {
            "by": by, "reason": str(reason or "").strip(), "round": round_,
            "at": now, "estop": True}
        self._ticket_pending_raisers.pop(ticket_hash, None)
        self._show_pending_raisers(ticket_hash)
        entry = {
            "hash": ticket_hash,
            "candidateHash": ticket.get("candidateHash"),
            "component": ticket.get("component"),
            "kind": ticket.get("kind"),
            "round": round_,
            "proposers": sorted(name for name in pending if name),
            "capabilities": list(ticket.get("capabilities") or []),
            "classCCapabilities": list(ticket.get("classCCapabilities") or []),
            "by": by,
            "reason": str(reason or "").strip(),
            "withdrewApprovals": withdrawn,
            "estop": True,
            "at": now,
            "state": "revoked",
        }
        if wal is not None:
            wal.record_ticket_revoked(dict(entry))
        self._approval_records.append({"record": "ticket-revoked", **entry})
        return {"hash": ticket_hash, "component": ticket.get("component"),
                "candidateHash": ticket.get("candidateHash"),
                "kind": "single", "round": round_,
                "state": "revoked", "durableRecord": "ticket-revoked",
                "withdrewApprovals": withdrawn}

    def _revoked_ticket_rows(self) -> list:
        """The revocation rows this session carries, for the halt report:
        `ticket-revoked` (single-party) and `quorum-revoked` rows closed by the
        halt. Reads the durable WAL and folds in the in-memory mirror, so a
        session with no open log still reports what its sweep revoked. Empty,
        never an error, when neither is readable."""
        rows: list = []
        seen: set = set()
        for record in list(self._wal_ledger_records()) + list(self._approval_records):
            kind = record.get("record")
            if kind in ("ticket-revoked", "quorum-revoked") \
                    and record.get("estop"):
                key = (kind, record.get("hash"), record.get("round"))
                if key in seen:
                    continue
                seen.add(key)
            if kind == "ticket-revoked":
                rows.append({
                    "hash": record.get("hash"),
                    "component": record.get("component"),
                    "candidateHash": record.get("candidateHash"),
                    "round": record.get("round"), "kind": "single",
                    "state": "revoked", "by": record.get("by"),
                    "reason": record.get("reason"), "at": record.get("at"),
                    "estop": bool(record.get("estop"))})
            elif kind == "quorum-revoked" and record.get("estop"):
                rows.append({
                    "hash": record.get("hash"),
                    "component": record.get("component"),
                    "candidateHash": record.get("candidateHash"),
                    "round": record.get("round"), "kind": "quorum",
                    "requestId": record.get("requestId"),
                    "state": "revoked", "by": record.get("by"),
                    "reason": record.get("reason"), "at": record.get("at"),
                    "estop": True})
        return rows

    def _unfinalized_decisions(self) -> list:
        """The `decisionId`s this session's WAL carries an `admit-decided` for with
        no terminal `admit-finalized`/`admit-abandoned` behind them (design 460
        §6.3): the two-phase admissions a halt strands mid-commit — a decision
        after `decided`, its plug settled or in flight, that never reached a
        terminal stage. `estop_report` lists them so the halt report and `revl
        recover` name the SAME decisions. In `admit-decided` order; a decision
        settled by a later `finalized`/`abandoned` (a plug that raised under the
        halt writes `abandoned {estop}`) is excluded. Empty, never an error, when no
        WAL is readable — the halt report degrades rather than crashing."""
        records = self._wal_ledger_records()
        settled = {r.get("decisionId") for r in records
                   if r.get("record") in ("admit-finalized", "admit-abandoned")}
        seen: set = set()
        out: list = []
        for r in records:
            if r.get("record") != "admit-decided":
                continue
            did = r.get("decisionId")
            if did in settled or did in seen:
                continue
            seen.add(did)
            out.append(did)
        return out

    @property
    def halted(self) -> bool:
        """Whether this session was E-STOPPED (item 443). A public read of the
        latch `_refuse_if_halted` enforces, so a caller that composes several
        session verbs into one (item 334's `Gate.propose` = compile + swap) can
        report the HALT as the halt rather than as whatever its last step raised.
        A halt dominates every other verdict, and a verdict is only dominated by
        something the reporter can SEE."""
        return bool(getattr(self, "_halted", False))

    def _refuse_if_halted(self, verb: str) -> None:
        """Every state-changing verb after an E-Stop refuses (item 443, open
        question 3: the instance is dead and recovery is the only path back).

        Resuming would re-enter a body that was cut mid-step, whose in-flight
        crossing may or may not have landed — exactly the "pretend it did not
        happen" the honest semantics forbids."""
        if getattr(self, "_halted", False):
            raise SessionError(
                f"`{verb}` is refused: this session was E-STOPPED and the "
                "instance is dead (item 443). There is no resume — reconcile "
                "with `revl recover --wal <file>`, or `unload` (which strands "
                "rather than unwinds) and start a fresh session")

    def _refuse_if_paused(self, verb: str) -> None:
        """A PAUSE in force refuses a new boundary crossing (item 473).

        This is the whole behavioural difference between a pause and a receipt
        that says "we breached". `slo.pause` writes the latch; without a reader
        that refuses, a paused session would keep dispatching and the declared
        response would be a line in a document rather than a stop.

        It is NOT `_refuse_if_halted` with a friendlier message, and the two
        refusals must not be merged:

          * a HALT is terminal — the instance is dead, its entries are STRANDED,
            and the only way back is `revl recover --wal <file>`;
          * a PAUSE is recoverable — the instance is ALIVE, every registered
            entry is still owed, nothing was stranded, and the way back is to
            lift the latch (`revl estop --clear`) and keep serving.

        So the refusal says which one it is and how to leave it, and `unload`,
        `state` and every read-only inspector stay open: a pause an operator
        cannot look at is a pause they cannot lift.
        """
        record = self.slo_paused()
        if record is None:
            return
        raise SessionError(
            f"`{verb}` is refused: this session's declared `slo` contract was "
            f"breached and the declared response PAUSED it ({record.get('reason')}). "
            "The instance is alive and nothing is stranded — no entry was "
            f"dropped. Lift the latch (`revl estop --clear {record.get('latch')}`) "
            "to resume dispatching, or `unload` to end the session; "
            "`slo_status` reports the breach that armed it")

    # -- session branching (roadmap item 250) ------------------------------

    def _fork_timeline(self, component: str | None):
        """The timeline the fork rewinds, with `at` bound and enumeration ready.
        Raises `SessionError` (recording off / unknown component / bad step)."""
        return self._timeline(component)

    def _fork_target(self, timeline, at: int) -> dict:
        """The hash payload binding a fork (item 250, Decision 1): the rewound
        span identity, the crossed set, the would-cross set, and the live
        composition. Any drift since enumeration — a new effect, a new emission,
        a swap — changes this, so `fork_confirm` refuses a stale hash exactly as
        `SessionOwner.approve` refuses a stale commit hash."""
        part = timeline.partition_tail(at)
        return {
            "component": timeline.component,
            "at": part["at"],
            "inversesRan": [e["index"] for e in part["inversesRan"]],
            "provisionsWithdrawn": [e["index"] for e in part["provisionsWithdrawn"]],
            "emissionsCrossed": [e["index"] for e in part["emissionsCrossed"]],
            "emissionsCompensated": [e["index"] for e in part["emissionsCompensated"]],
            "wouldCrossOnRewind": [e["index"] for e in part["wouldCrossOnRewind"]],
            "unrestored": [e["index"] for e in part["unrestored"]],
            "composition": sorted(
                c.get("name") for c in (self.ir or {}).get("components") or []),
        }

    @staticmethod
    def _fork_hash(target: dict) -> str:
        import json  # noqa: PLC0415 — stdlib
        return hashlib.sha256(
            json.dumps(target, sort_keys=True).encode("utf-8")).hexdigest()

    def _fork_report(self, timeline, at: int) -> dict:
        """Build the honest fork report from the total tail partition (item 250,
        Decision 3), plus the `residue.clean` verdict and the binding hash."""
        part = timeline.partition_tail(at)
        queue = []
        if self._owner is not None:
            queue = [d.descriptor() for d in self._owner._queue]
        crossed = part["emissionsCrossed"]
        offset = part["emissionsCompensated"]
        would = part["wouldCrossOnRewind"]
        unrestored = part["unrestored"]
        clean = not (crossed or offset or would or unrestored)
        outstanding = sorted(
            e["index"] for e in (crossed + offset + would + unrestored))
        target = self._fork_target(timeline, at)
        report = {
            "forked": False,                       # enumeration only; nothing rewound
            "at": part["at"],
            "atLabel": part["atLabel"],
            "parent": self._session_id,
            "rewound": {
                "inversesRan": part["inversesRan"],
                "provisionsWithdrawn": part["provisionsWithdrawn"],
            },
            "droppedDeferred": queue,              # held, never crossed
            "emissionsCrossed": crossed,
            "emissionsCompensated": offset,
            "wouldCrossOnRewind": would,
            "unrestored": unrestored,
            "residue": {
                "clean": clean,
                "outstanding": outstanding,
                "proof": (
                    f"{len(crossed)} emission(s) crossed the boundary between step "
                    f"{part['at']} and head and cannot be undone; {len(would)} "
                    "inverse(s) whose scope crosses the boundary were enumerated "
                    f"but not fired; {len(unrestored)} step(s) could not be "
                    "restored. All are listed above. The host-confined fs state "
                    "and provisions above this line were restored to step "
                    f"{part['at']}; nothing else is claimed." if not clean else
                    "the rewound span is only host-confined witnessed effects, "
                    "provisions, and held sends: nothing crossed, nothing would "
                    "cross on rewind, nothing was left unrestored — a provably "
                    "exact rewind to step " + str(part["at"]) + "."),
            },
            "warning_emissions": (
                f"{len(crossed)} emission(s) are still out in the world."
                if crossed else "no emission crossed the boundary in the rewound "
                "span."),
            "guarantee": replay_module().GUARANTEE,
            "hash": self._fork_hash(target),
        }
        return report

    def fork(self, at: int, component: str | None = None) -> dict:
        """Step 1 of the two-step, hash-bound session fork (item 250, Decision 1).

        ENUMERATES: walks the whole tail (steps > `at`) into the total honest
        partition (Decision 3) and returns the fork report plus a `hash` binding
        the rewound span and the live composition. Nothing is rewound yet, no
        workspace state changes, no branch is minted — the crossed-emission and
        would-cross-on-rewind residue MUST be seen (and acknowledged through the
        hash) before the rewind happens.

        Refuses up front (a clear diagnostic, no side effect): a fork whose tail
        contains a `KIND_OPAQUE` step the recorder cannot restore (Decision 3); a
        fork whose rewound span holds a declared non-idempotent-total inverse
        (Decision 5); and a fork before an already-flushed commit boundary
        (Decision 6)."""
        self._require()
        timeline = self._fork_timeline(component)
        try:
            at = timeline._bound(at)
        except replay_module().ReplayError as error:
            raise SessionError(str(error)) from None
        self._fork_refuse(timeline, at)
        report = self._fork_report(timeline, at)
        self._fork_pending = {
            "hash": report["hash"], "at": at, "component": timeline.component,
        }
        return report

    def _fork_refuse(self, timeline, at: int) -> None:
        """The Slice-1 fork refusals (item 250, Decision 3/5/6). Each raises a
        `SessionError` with a clear diagnostic and touches nothing."""
        # Decision 6: a fork whose `at` lies before a crossing that has already
        # durably committed (a `flushed`/`commit-approved` record exists) is
        # refused — you cannot rewind past a send that already committed and
        # closed. Within one uncommitted activation there are no such records.
        if self._has_committed_boundary():
            raise SessionError(
                "fork refused: this session's WAL already carries a durably "
                "committed crossing (a `flushed`/`commit-approved` record). A fork "
                "cannot rewind to a point before a send that has already committed "
                "and closed — the rewindable window is [last commit boundary, head] "
                "(item 250, Decision 6)")
        hazards = timeline.fork_hazards(at)
        if hazards["opaque"]:
            labels = ", ".join(e["label"] for e in hazards["opaque"])
            raise SessionError(
                "fork refused: the tail contains a KIND_OPAQUE step the recorder "
                f"cannot restore ({labels}). The fork must not claim step-{at} "
                "state over a disposer it cannot run, so it is refused up front "
                "rather than shipping an unrestored item and a false 'actually at "
                "step k' (item 250, Decision 3)")
        if hazards["nonIdempotent"]:
            labels = ", ".join(e["label"] for e in hazards["nonIdempotent"])
            raise SessionError(
                "fork refused: the rewound span contains a declared "
                f"non-idempotent-total inverse ({labels}). A crash mid-fork could "
                "re-run it against a partially rewound workspace and double-apply "
                "it, so Slice 1 refuses the span rather than shipping an unsound "
                "recovery (item 250, Decision 5)")

    def _has_committed_boundary(self) -> bool:
        """Whether this session's WAL already carries a durably committed crossing
        (item 250, Decision 6). Reads the on-disk WAL through the tier-agnostic
        core; a session with no WAL open has none."""
        wal = self.recorder.wal if self.recorder is not None else None
        if wal is None:
            return False
        from ..wal import read_wal  # noqa: PLC0415 — tier-agnostic core, lazy
        try:
            doc = read_wal(wal.path)
        except OSError:
            return False
        return any(r.get("record") in ("flushed", "commit-approved")
                   for r in doc["records"])

    #: item 250, Slice 2: the provenance the item asks a branch to preserve that
    #: this runtime does NOT record, each with the reason. The branch report and
    #: the durable `fork-branch` record carry it verbatim, so a consumer reading
    #: either is told what does not carry over instead of inferring from silence
    #: that everything did. Removing an entry from here is a claim: it means the
    #: WAL now records that axis and a branch really can reproduce it.
    _BRANCH_NOT_PRESERVED = (
        {"axis": "providerVersions",
         "why": "the WAL records no provider or runtime version per step, so the "
                "branch cannot claim the parent's provider set was pinned"},
        {"axis": "seedsAndClock",
         "why": "no RNG seed or clock reading is recorded, so a branch is a "
                "divergent continuation, not a bit-reproducible replay"},
        {"axis": "modelDecisions",
         "why": "each session's own WAL records its model decisions (model, "
                "usage, latency, attempts; item 250 Slice 3a) but the branch "
                "does not copy the parent's decisions below the fork point onto "
                "its record, and no prompt/response digest, tool call, "
                "temperature or seed is recorded, so no counterfactual replay "
                "mode can be honest yet"},
    )

    def _branch_provenance(self, at: int) -> dict:
        """What a branch minted at step `at` actually inherits, and what it does
        not (item 250, Slice 2).

        The roadmap item asks the branch to preserve component generation, source
        hash, provider versions, capability surface, LLM/tool calls, seeds and
        clock state, WAL position and inverse witnesses. Four of those are
        recorded today and are stated as facts; the rest are not recorded at all,
        and are enumerated in `notPreserved` rather than quietly omitted — the
        same honest-partition discipline the fork report itself follows."""
        import json  # noqa: PLC0415 — stdlib
        ir = self.ir or {}
        caps = sorted({token
                       for extern in ir.get("externs") or []
                       for token in extern.get("capabilities") or []})
        digest = hashlib.sha256(
            json.dumps(ir, sort_keys=True).encode("utf-8")).hexdigest()
        source = (self.origin or {}).get("source")
        preserved = {
            "at": at,
            "composition": sorted(self._component_names(ir)),
            "generation": self._generation,
            "irDigest": digest,
            "capabilities": caps,
            "walPosition": self._wal_position(),
        }
        if isinstance(source, str):
            preserved["sourceDigest"] = hashlib.sha256(
                source.encode("utf-8")).hexdigest()
        return {"preserved": preserved,
                "notPreserved": [dict(e) for e in self._BRANCH_NOT_PRESERVED]}

    def _wal_position(self) -> int | None:
        """How many records this session's WAL held when the branch diverged — the
        durable position the branch's history continues from. `None` when no WAL
        is open (nothing durable to position against)."""
        wal = self.recorder.wal if self.recorder is not None else None
        if wal is None:
            return None
        from ..wal import read_wal  # noqa: PLC0415 — tier-agnostic core, lazy
        try:
            return len(read_wal(wal.path)["records"])
        except OSError:
            return None

    def _ensure_wal_open(self) -> None:
        """Open this session's durable WAL if none is open (item 250): the fork
        bracket (`fork-begin`/`fork-complete`/`fork-frozen`) must be durable, the
        approval spend must be durable (item 246, Decision 2), and the MCP
        session otherwise leaves the WAL closed.

        "None is open" includes a WAL object whose handle was closed — a closed
        log is not a durable sink. Only ever called on a LIVE session (load, and
        `fork_confirm`); the terminal closers (`_commit_wal`, `_close_wal`) are
        each followed by `_reset`, so this never re-opens past an
        `activation-complete` marker. `Recorder.open_wal` rebinds the live
        timelines, so a log opened here actually receives their step records."""
        if self.recorder is None:
            return
        wal = self.recorder.wal
        if wal is None or not getattr(wal, "is_open", True):
            from ..wal import default_wal_path  # noqa: PLC0415
            path = (getattr(wal, "path", None) if wal is not None else None) \
                or self._wal_path or default_wal_path(self._session_id)
            self.recorder.open_wal(path, self._generation)

    def fork_confirm(self, fork_hash: str) -> dict:
        """Step 2 of the session fork — PERFORMS (item 250, Decision 1 sequence).

        Re-derives the hash and refuses on any drift (a fresh report, a result not
        an error, exactly as `commit_confirm` refuses a stale manifest). On match:
        writes `fork-begin` to the parent WAL, runs the scope-gated rewind to k
        (Decision 2, host-confined inverses only), drops the parent deferral queue,
        FREEZES the parent (non-callable, Decision 4), snapshots the step-k state,
        mints the branch identity (fresh session_id + WAL + SessionOwner, no
        approval carry — item 246 invariant 5), restores the snapshot into the
        branch, and writes `fork-frozen`/`fork-complete`. The branch inherits the
        applied auto-approve rules with the parent's spend and review bind, so the
        fork grants no authority the parent had not already granted itself.

        Returns `{forked, at, parent, branch, rewound, residue, ..., branchSession}`
        where `branchSession` is the live branch `Session` (the only live
        continuation over the shared workspace)."""
        self._require()
        pending = self._fork_pending
        if pending is None:
            raise SessionError(
                "no fork is pending — call `fork(at)` first to enumerate and "
                "acknowledge the crossed and would-cross residue (item 250)")
        timeline = self._fork_timeline(pending["component"])
        at = pending["at"]
        current = self._fork_hash(self._fork_target(timeline, at))
        if fork_hash != current:
            self._fork_pending = None
            return {"forked": False, "refused": True,
                    "reason": ("stale fork hash — the timeline or the live "
                               "composition changed since enumeration, so the "
                               "confirm is refused. Re-enumerate: what is rewound "
                               "must be exactly what was acknowledged (item 250, "
                               "Decision 1)"),
                    **self._fork_report(timeline, at)}

        report = self._fork_report(timeline, at)
        crossed = report["emissionsCrossed"]
        would = report["wouldCrossOnRewind"]
        dropped = report["droppedDeferred"]

        # 1. the fork bracket opens durably, BEFORE the rewind touches the fs.
        self._ensure_wal_open()
        wal = self.recorder.wal if self.recorder is not None else None
        if wal is not None:
            wal.record_fork_begin(parent=self._session_id, at=at,
                                  crossed=crossed, would_cross=would)

        # 2. the scope-gated, non-emitting rewind to k (Decision 2).
        rewind = self._run(timeline.step_back(at, compensate=False))

        # 3. drop the parent deferral queue — the held sends never crossed.
        if self._owner is not None:
            self._owner._queue = []

        # 4/5. snapshot the step-k state, then FREEZE the parent.
        snap = self.snapshot()
        parent_id = self._session_id
        branch_id = None

        # 6. mint the branch identity over the (now rewound) shared workspace.
        branch = Session()
        branch.approval_policy = self.approval_policy
        # issue #3430: the face follows the branch, so its surface check does
        branch.served_surface_check = self.served_surface_check
        branch.approval_separation = self.approval_separation
        # the durability posture rides with the policy: a fork must not become a
        # session where an approved caller value is recorded that the parent's
        # operator had withheld.
        branch.approval_record_values = self.approval_record_values
        branch.sandbox = self.sandbox
        # issue #2690: the operator's attempt budget is serve configuration,
        # and the branch replaces the parent as the live session, so carrying
        # it keeps `attemptsRemaining` on the branch's refusals. The count
        # itself starts fresh: the branch is a new session with its own loop
        # axes, which is what a new unit of work means here.
        branch.attempt_limit = self.attempt_limit
        # the rule-bound authority state rides with the rules it bounds. `branch`
        # is a fresh Session, so its budget and review dicts start empty and
        # `_install_auto_approve_rules` would read the inherited rules as a first
        # sighting — deriving a fresh `uses`/`ttl` budget from the rule text and
        # re-snapshotting the review bind. That renews authority the parent had
        # already spent, and the renewal IS the escape rather than a detail: the
        # parent is frozen by this call, so the branch is the only live
        # continuation. Carrying both is strictly narrower — a spent budget stays
        # spent and a reviewed blast set stays as narrow as it was — so the fork
        # still carries no *approval* (item 246 invariant 5), only the state that
        # refuses one.
        branch._auto_spend = dict(self._auto_spend)
        branch._auto_reviewed = dict(self._auto_reviewed)
        # item 334: the review bind's signature half carries for the same reason
        # its name half does — a branch that re-snapshot it would re-review the
        # rule against whatever code the parent generation was running, which on
        # the propose path is the agent's.
        branch._auto_reviewed_sig = {k: dict(v)
                                     for k, v in self._auto_reviewed_sig.items()}
        branch.restore(snap)               # fresh session_id + owner; no approval carry
        # #4826 research: carry the parent's memory onto the branch, placed AFTER
        # the restore so the carry does not depend on `_boot` not rebinding it.
        branch._former_realms = {**self._former_realms, **branch._former_realms}  # the boot refreshed the snapshot's names; branch wins per key
        if self._wal_path:
            # keep the branch's distinct WAL beside the parent's, rather than in
            # the shared per-user state dir, when the parent named an explicit one
            import os  # noqa: PLC0415 — stdlib
            branch._wal_path = os.path.join(
                os.path.dirname(os.path.abspath(self._wal_path)),
                f"revl-branch-{branch._session_id}.wal")
        branch._ensure_wal_open()          # a distinct branch WAL
        branch_id = branch._session_id

        # 6b. the branch side of the lineage (item 250, Slice 2). Slice 1 wrote
        # the edge only on the parent (`fork-complete {branch}`), so a branch WAL
        # read on its own — the artifact a post-mortem tool is handed first —
        # could not say it was a branch, name its parent, or name the step it
        # diverged at. It carries what the branch inherits AND, explicitly, what
        # it does not.
        import os.path  # noqa: PLC0415 — stdlib
        provenance = self._branch_provenance(at)
        branch_wal = branch.recorder.wal if branch.recorder is not None else None
        if branch_wal is not None:
            branch_wal.record_fork_branch(
                branch=branch_id, parent=parent_id, at=at,
                parent_wal=(os.path.abspath(self._wal_path)
                            if self._wal_path else None),
                preserved=provenance["preserved"],
                not_preserved=provenance["notPreserved"],
                crossed=crossed, would_cross=would)

        # 7. close the bracket on the parent WAL and retire the parent.
        if wal is not None:
            wal.record_fork_frozen(parent=parent_id, at=at)
            wal.record_fork_complete(branch=branch_id)
            wal.close()
        self._frozen = True
        self._fork_at = at
        self._fork_pending = None

        return {
            **report,
            "forked": True,
            "parent": parent_id,
            "branch": branch_id,
            "lineage": provenance,
            "rewound": {
                "inversesRan": rewind["inversesRan"],
                "provisionsWithdrawn": rewind["provisionsWithdrawn"],
            },
            "droppedDeferred": dropped,
            "branchSession": branch,
        }

    # -- teardown plumbing -------------------------------------------------

    def _surface_compensation_residue(self, owner) -> list:
        """Collect the session's unresolved compensation residue at the teardown
        boundary (item 247 gap 2, design Decision 2 / Slice 3) and count each as
        a residue prompt (the same `prompts["residue"]` channel a flush-residue
        uses — item 246, so prompts-per-session reflects an offset that did not
        land). Returns the residue records for the boundary report. Empty and
        prompt-neutral when nothing was owed (a clean or compensation-free
        session), so the report and metrics stay byte-identical there.

        Called BEFORE the `prompts` snapshot and `_reset`, once the frames'
        Phase-2 drain and the owner's `finalize_abort` have run."""
        residue = ([] if owner is None
                   else owner.collect_compensation_residue())
        # Issue #3381: records left by frames disposed at an earlier swap are
        # no longer in the owner's registry; the driver holds them until an
        # answer reports them. Merged by identity, then drained.
        seen = {id(rec) for rec in residue}
        residue += [rec for rec in _drain_driver_residue(self._driver)
                    if id(rec) not in seen]
        if owner is not None:
            owner.prompts["residue"] += len(residue)
        return residue

    def _teardown_report(self, driver, residue=()) -> dict:
        """The R4 residue checks after a teardown, and the drained trace.

        `residue` is the session's compensation residue at this boundary: an
        offset that was owed and did not land (teardown-contract.md, "the merged
        residue schema", `state: "unresolved"`). R4 itself checks in-process
        state only, so an unresolved compensation used to leave `noResidue`
        true beside a non-empty `compensationResidue`, a verdict claiming a clean
        undo that did not happen. When there is any, a fifth check,
        `compensations`, is present and false, and `noResidue` is false with it.
        A boundary with none keeps the four checks, byte-identical."""
        checks = {
            "registry": driver.root.registry.size == 0,
            "provisions": driver.root.reflect.store == {},
            "effects": (driver.root.fiber._disposables.length
                        == driver._baseline_disposables),
            "listeners": driver._hooks() == driver._baseline_hooks,
        }
        if residue:
            checks["compensations"] = False
        detail = {
            "registrySize": driver.root.registry.size,
            "provisions": sorted(driver.root.reflect.store),
            "disposables": driver.root.fiber._disposables.length,
            "disposablesBaseline": driver._baseline_disposables,
        }
        # issue #3511: a child process group the shell table had to kill at
        # its close is residue (killed already, named here). Present only when
        # there is one, so a session that ran no command is byte-identical.
        from ..stdlib_hosts import take_child_residue  # noqa: PLC0415
        children = take_child_residue()
        if children:
            checks["children"] = False
            detail["children"] = [dict(record, line=line) for record, line in children]
        unverified = self._check_host_resources(driver, checks, detail)
        driver.runtime.set_trace(None)
        report = {"noResidue": all(checks.values()) and not unverified,
                  "checks": checks, "detail": detail,
                  "trace": driver.drain_events()}
        if unverified:
            report["unverified"] = unverified
        trusted = _trust_the_author(self.ir)
        if trusted:
            report["trustTheAuthor"] = trusted
        return report

    @staticmethod
    def _check_host_resources(driver, checks: dict, detail: dict) -> list:
        """Issue #1859: the four counters above see the disposer RUN, not the
        resource RELEASED. An undo that is not the acquire's release, or a
        release that raised, still drains the effect stack. The host trace
        pairs each `new`/`open` with its `drop`/`close`
        (`fault._unreleased_host_resources`, the lifecycle `no_residue`
        rule), so it is the fifth check. With no host trace the check cannot
        run: it is returned as unverified, and `noResidue` is never true on a
        check that did not run. Issue #3382: the driver pairs the events as
        they are logged (`fault._HostResources`), so this reads the handles
        left open rather than replaying the driver's whole host trace."""
        resources = getattr(driver, "host_resources", None)
        if resources is None:
            return ["hostResources"]
        unreleased = resources.unreleased()
        checks["hostResources"] = not unreleased
        detail["unreleased"] = unreleased
        return []

    def _commit_wal(self, driver) -> None:
        """Stamp `activation-complete` and close the session's WAL (the recorder
        owns it in a Session; the driver's own `_commit_wal` is for `revl run`).

        A session `commit` is a TERMINAL event, so the WAL closes here — unlike
        `revl run`, whose driver keeps the log open for the run's whole life so
        steady-state crossings are recorded and closes it at teardown (issue
        #536). `Recorder.commit_wal` no longer closes, so this closes explicitly
        and keeps the session's on-disk log byte-identical to before."""
        if self.recorder is not None and self.recorder.wal is not None:
            names = [c.get("name") for c in (self.ir or {}).get("components") or []]
            self.recorder.commit_wal(names)
            self.recorder.wal.close()

    def _close_wal(self) -> None:
        wal = self.recorder.wal if self.recorder is not None else None
        if wal is not None and getattr(wal, "is_open", True):
            wal.close()

    @_one_turn
    def _reset(self) -> None:
        self.stop_wall_clock()
        if self._driver is not None:
            self._driver.runtime.clear_session_owner()
        # item 330: drop the admit-crossing binding so a torn-down session is
        # never reachable through `stdlib/admit.rvl` (only the live one is).
        from . import admit_bridge as _admit_bridge  # noqa: PLC0415
        if _admit_bridge.current() is self:
            _admit_bridge.bind(None)
        # item 403: likewise drop the reflection-query binding so a torn-down
        # session is never reachable through `stdlib/reflect.rvl` (only the live
        # one is).
        from . import reflect_bridge as _reflect_bridge  # noqa: PLC0415
        if _reflect_bridge.current() is self:
            _reflect_bridge.bind(None)
        # item 473: the teardown is the LAST generation boundary, so the final
        # generation gets its receipt here. Before `self._driver = None`: the
        # trace the measurement reads lives on the driver.
        self._seal_generation()
        self._driver = None
        self._module = None  # issue #3614: no composition, no module
        self._close_loop()
        # issue #1720: a plain unload left the generation's WAL file open, and
        # the next `load` opens a new recorder and log, so every recorded load
        # leaked one descriptor. Every record is already flushed and fsync'd,
        # so closing changes nothing on disk; a closed log reads as absent to
        # `_approval_wal`, exactly as after `commit_confirm` or `abort`.
        self._close_wal()
        # the teardown boundary is the last generation boundary this session will
        # see, so settle any approval the outgoing generation spent before the
        # owner that recorded the spend is dropped — otherwise a fresh `load`
        # seeds the next owner from an entry still reading `consumed: False` and
        # a single-use approval re-arms across the unload.
        self._settle_approval_spend(self._owner)
        # issue #1738: the commit session ends here; keep its prompt tally.
        self._loop_axes.close_owner(self._owner)
        self._owner = None
        self._actions = []
        self._act_calls = []
        self._act_approvals = {}
        self._act_grants = 0
        self.ir = None
        self.previous = None
        self.origin = None
        self.previous_origin = None
        self.previous_agent_authored = True
        self.draft = None
        self._generation = 0
        # item 473: a fresh session has measured nothing. The PAUSE is not
        # cleared here and that is deliberate — the latch is on disk and outlives
        # the session, so clearing the member would only make this process blind
        # to a stop that is still in force. `revl estop --clear` lifts it.
        self._slo_cursor = 0
        self._slo_decisions = 0
        self._slo_last = None
        self._slo_ir = None
        self._slo_composition = None
        self._slo_explicit = False
        # the surface epoch resets with the generation: a fresh (unloaded) session
        # is at 0, and the next `load` moves it to 1 alongside the generation
        # (design 460 §3).
        self._surface_epoch = 0
        self._history = []
        # #4826 research: the former-realm memory (#2586) does NOT die with the
        # generation, like the rule-bound review bind and spent budget below.
        # It belongs to the session, not to one composition: clearing it here
        # would let `unload`+`load` — an ungated verb pair — forget a name
        # withdrawn in an earlier committed generation, so the next change
        # could add that name back outside the realms a realm-scoped rule
        # selected it by. `_record_generation` refreshes a name's entry on
        # every admission; only names the running generation no longer holds
        # are compared against the memory. The reset boundary for this memory
        # moves from `unload` to a fresh `Session` (process restart).
        # item 246: the class map, the outstanding-ticket table, and the approval
        # ledger are session-scoped — a new session starts with none, so a token
        # minted in one session can never be replayed in a later one over the same
        # workspace (invariant 5). `approval_policy` is a serve-time binding and is
        # deliberately NOT reset here.
        self._class_map = None
        self._tickets = {}
        self._ticket_refusals = {}
        self._ticket_proposers = {}
        self._ticket_rounds = {}   # indexes `_ledger`; dies with it
        self._ticket_pending_raisers = {}   # issue #3216: dies with the table
        self._ledger = []
        self._grants = []
        self._grants_consumed = 0
        self._lease_providers = {}
        # item 251 Slice 2: the MATERIALIZED rules die with the generation - the
        # next `load` rebuilds them from the bound policy. The H1 review bind and
        # the spent budget do NOT die with it: both are keyed by the rule's
        # canonical DSL and belong to the rule, which lives in the serve-time
        # `self.sandbox` binding this method deliberately preserves (see the
        # `approval_policy` note above). Clearing them here would re-arm a rule the
        # operator had exhausted and re-snapshot the blast set it was reviewed
        # against, so `unload`+`load` - an ungated verb pair - would renew the
        # authority that only the `approve`-gated apply/revoke path may grant. The
        # budget is STATE, not a function of the rule text (see
        # `_install_auto_approve_rules`), so it must outlive the generation that
        # materialized it exactly as the rule it bounds does.
        self._auto_rules = []
        self._approval_records = []
        # roadmap item 471: the multi-party decision graph dies with the session
        # exactly as the ledger it keys into does, so a vote cannot outlive the
        # session that recorded it (invariant 5).
        self._quorums = {}
        self._quorum_receipts = {}
        # item 290, §4: the session gauntlet dossiers die with the session
        # exactly as the ledger and the grants they stand beside do (invariant
        # 5). Evidence is a statement about a graded candidate under THIS
        # session's authority; a torn-down session's dossier must not admit a
        # later composition on a reused Session object.
        self._gauntlet_dossiers = {}
        self._auto_consumed = 0
        self._distillation_seq = 0
        # item 310: the seam-method cache is session-scoped, exactly as the ledger
        # and grants are (a cached result cannot outlive the session that
        # authorized its miss).
        self._cache_index = {}
        self._cache_entries = {}
        self._cache_pure = {}
        self._cache_inval_epoch = {}
        self._cache_inval_tokens = set()
        self._cache_hits = 0
        # item 250: a torn-down session is not a frozen one — clear the fork state
        # so a reused Session object starts fresh and callable.
        self._frozen = False
        self._fork_at = None
        self._fork_pending = None
        # item 443: the halt is dropped with the session it killed, so a REUSED
        # Session object starts callable again. The runtime latch is NOT cleared
        # here — a halt is process-global and only an operator (or a fresh
        # process) lifts it, which is why `unload` under a halt still strands.
        self._halted = False
        # a turn queued by a call that never drained belongs to the composition
        # being torn down; it must not shape the next admission surface.
        self._pending_admits = []

    # -- the per-turn admit+run crossing (roadmap item 330) ----------------

    def admit(self, source: str, granted=None, *,
              filename: str = "<turn>.rvl",
              modules: dict[str, str] | None = None) -> AdmitVerdict:
        """Admit and wire a per-turn source into the RUNNING composition — the
        first-class admit+run crossing (roadmap item 330).

        This is the host target of the classified in-language `admit` crossing
        (stdlib/admit.rvl + revl.mcp.admit_bridge, docs/mcp-bridge.md): a running
        composition hands a model-authored per-turn `source` and the set of
        service names it is `granted` to reach, and gets back an `AdmitVerdict`.
        The verdict is the type judgment that IS the permission decision — a
        REFUSAL is the repair signal handed back as data, never a raised error
        the turn cannot catch — plus, on admission, a handle whose crossings
        register into THIS session's 245 frame.

        The decision applies the item-329 untrusted-author profile: the turn may
        declare no new `extern`/host-block (no smuggled host code, G8), may reach
        no service outside `granted` (the allowlist), and may not name a REALM
        (G9). And it is ADDITIVE only — a turn that would replace a running
        component is refused, because an untrusted turn composes granted
        providers, it never swaps them.

        On that last refusal, and why "additive, torn down with the turn" was not
        a reason to leave it out. Item 334 slice 2 wired the realm refusal into
        `Gate.propose` alone, arguing that a proposal replaces the composition
        and keeps serving while a per-turn admit is the same question with a
        shorter blast radius. Shorter in DURATION, identical in AUTHORITY:
        `_wire_turn` rebuilds the class map over the MERGED composition — it has
        to, skipping it was a total class-(c) bypass — so the turn's components
        are in `self.ir` and `ClassMap.component_realm` reads their `isolate` map
        like any other. The realm the turn wrote for itself is therefore the
        `ticket["realm"]` half of every standing-approval and auto-approve match
        the turn's own crossings are judged by. A turn that lives for one call
        still gets that call, and one covered class-(c) crossing is a complete
        exfiltration. The asymmetry is closed rather than inherited; it now costs
        an untrusted turn exactly what it costs an untrusted proposal, which is
        the shared realm it was going to get by saying nothing.
        """
        from ..admit_profile import AdmissionProfile  # noqa: PLC0415
        from ..compiler import compile_source  # noqa: PLC0415
        from ..errors import RevlError  # noqa: PLC0415

        self._require()
        if self._owner is None:
            raise SessionError(
                "admit needs a running session owner (item 245) — load a "
                "composition first, so the turn's crossings have a frame to "
                "register into")
        profile = AdmissionProfile.untrusted_author(granted or ())
        # the composition this turn is decided against: the running one widened
        # by every turn already queued in this call, so two turns admitted in one
        # call are checked against each other exactly as two admitted in separate
        # calls are. Nothing is queued outside a call that drives the loop, and
        # the surface is then the running composition itself.
        surface = self._admission_surface()
        try:
            turn_doc = compile_source(source, filename, manifest=surface,
                                      modules=modules, profile=profile)
        except RevlError as error:
            # the refusal is the repair signal — returned as a verdict, the
            # running composition untouched, never raised into the turn.
            return AdmitVerdict(False, message=str(error),
                                code=getattr(error, "code", None),
                                plain=getattr(error, "plain", None))

        running = {c["name"] for c in surface.get("components") or []}
        clash = sorted(c["name"] for c in turn_doc["components"]
                       if c["name"] in running)
        if clash:
            return AdmitVerdict(False, code="G2", message=(
                f"admission refused: the per-turn source would replace running "
                f"component(s) {', '.join(clash)}. An admitted turn composes "
                f"granted providers into the running composition; it does not "
                f"swap them (item 330 is additive-only — hot-swap is `revl_swap`, "
                f"a separate, operator-gated verb)."),
                plain=_plain_sentence("G2", "replace", clash[0]))

        keys = tuple(k for c in turn_doc["components"]
                     for k in (c.get("provides") or {}))
        # WIRING vs DECISION. Admitting is the decision; wiring the turn into the
        # live driver needs the event loop, which may already be running when the
        # admit arrives THROUGH the in-language crossing (that call is itself
        # driving the loop). So, exactly as the self-evolution loop never swaps
        # synchronously (`demo/evolve_bridge.propose`), a turn admitted from
        # inside a live call is QUEUED and wired the moment that call returns; a
        # turn admitted directly (no loop in flight) wires now.
        # design 460 §2.1: the re-admittable turn bundle the decision record
        # carries — the source verbatim (not the compiled IR), so a restart
        # re-runs the checker and the untrusted-author profile over it. Threaded
        # into `_wire_turn` alongside the compiled `turn_doc` so the durable
        # `admit-decided` record names what forward recovery would re-admit.
        turn_bundle = {"sources": {filename: source},
                       "granted": sorted(granted or ()),
                       "modules": dict(modules or {})}
        if self._loop is not None and self._loop.is_running():
            self._pending_admits.append((turn_doc, turn_bundle))
        else:
            self._wire_turn(turn_doc, bundle=turn_bundle)
        return AdmitVerdict(True, handle=AdmitHandle(self, keys), keys=keys)

    @_one_turn
    def _wire_turn(self, turn_doc: dict, *,
                   bundle: dict | None = None) -> tuple[str, ...]:
        """Plug an admitted turn's components into the LIVE driver with the
        session owner active — so every frame the turn builds joins the same
        live-frame registry the enclosing session's commit/abort iterate — then
        adopt the turn into the live composition ir so `call`, commit and abort
        span it. Returns the turn's provided keys.

        Two-phase commit (design 460 §2). When the session is recording, wiring
        writes three durable stage records around the runtime touch:
        `admit-decided` after the pre-plug gates cleared and the spends were
        committed and BEFORE the plug, `admit-applied` after the plug settled and
        the turn was adopted, `admit-finalized` after the per-generation indexes
        were installed. A plug that raises disposes the turn's already-plugged
        fibers and, once that cleanup resolves, writes `admit-abandoned
        {plug-failed}`, so the crash window between "gate decided" and
        "composition live" is a settled decision on disk rather than an ambiguous
        one a restart has to guess at; if a fiber cannot be disposed the decision
        is left owed rather than falsely settled (issue #644). `bundle` is the
        re-admittable turn source the `admit-decided` record carries (§2.1); a
        `_wire_turn` reached without one (a legacy internal call) writes no records
        and keeps today's in-process-only atomicity.

        Under the item-329 no-extern profile the turn holds no host code of its
        own; its granted-emission and witnessed-fs crossings execute in the
        granted PROVIDERS' frames (already in the owner registry). Plugging the
        turn is what makes those providers reachable from the turn and its own
        provided keys callable, all inside the one 245 frame.

        Wiring WIDENS the callable surface, so it is a generation change and it
        rebuilds every per-generation index the same way `load` and `swap` do —
        the class map first of all. Skipping that rebuild was a TOTAL class-(c)
        approval bypass: the turn's keys became callable immediately, but
        `ClassMap.classify_call(turnKey, m)` found no provider in the STALE map,
        the per-call decision read that as "not a boundary call", and a crossing
        that prompts when called directly fired through the turn with no ticket,
        no ledger entry and no posture counter. The turn needs no host code of
        its own for that — the item-329 untrusted-author profile is not a
        mitigation, because the turn only forwards to a GRANTED provider whose
        emission is class (c).

        The gates that decide BEFORE the runtime is touched therefore run before
        the plug, against the composition that WILL be live: the activation gate
        over the turn's own activation bodies (a class-(c) emission moved into
        the turn's activation body fires at wire time, before any call exists to
        gate), and the lease gate over the turn's acquisitions. A refusal there
        leaves the running composition untouched — nothing is plugged, nothing
        is adopted."""
        driver = self._driver
        runtime_mod = driver.runtime
        turn_components = list(turn_doc["components"])

        # design 460 §4 (Slice 2, same-process): the applied set closes the
        # double-wire hazard before any gate re-spends or any fiber is re-plugged.
        # Keyed by the turn's CONTENT (source, granted, base manifest), so the
        # identical turn wired twice plugs once and returns the recorded keys.
        content_key = self._turn_content_key(bundle) if bundle is not None \
            else None
        if content_key is not None and content_key in self._applied_decisions:
            return self._applied_decisions[content_key]

        # the post-admission composition, built BEFORE anything is plugged so the
        # pre-boot gates decide against the surface the turn actually creates.
        merged = self._merged_turn_ir(turn_doc)
        turn_names = {c["name"] for c in turn_components}
        new_map = self._build_class_map(merged)
        # item 294: an admitted turn may not self-mint a lease either. Scoped to
        # the turn's own acquisitions — the base's were satisfied at load.
        self._enforce_lease_gate({"components": turn_components})
        # item 246, Fix 1: the turn's ACTIVATION body answers for its class-(c)
        # crossings before it runs, exactly as a loaded/swapped generation does.
        # `spends` collects the requestIds committed here so the decision record
        # can name the authority it spent (§2.1).
        spends: list[str] = []
        self._enforce_activation_gate(merged, new_map, components=turn_names,
                                      spent_out=spends)
        # item 310, surface H: a turn widens the composition, so a cached method
        # the turn newly resolves (or newly reaches) is folded against the MERGED
        # closure before anything is plugged.
        self._check_cache_applicability(merged, new_map)

        # design 460 §2: STAGE 1. Every pre-plug gate cleared and the spends are
        # committed, so the decision — and the authority already on the ledger
        # behind it — is durable BEFORE the runtime is touched. Written only when
        # recording (a WAL-less session keeps today's in-process atomicity, §8).
        # `decisionId` binds the seq the record will occupy, so two admits of the
        # same turn text at different WAL positions are distinct durable decisions.
        wal = self._approval_wal()
        decision_id = None
        if wal is not None and bundle is not None:
            base_hash = self._base_manifest_hash()   # base: turn not yet adopted
            decision_id = _decision_id_of(
                bundle["sources"], bundle["granted"], base_hash, wal._seq)
            keys_preview = [k for c in turn_components
                            for k in (c.get("provides") or {})]
            wal.record_admit_decided(
                decision_id=decision_id, turn=bundle,
                expected={"generation": self._generation,
                          "surfaceEpoch": self._surface_epoch,
                          "baseManifestHash": base_hash,
                          # the class-map digest is over the MERGED composition —
                          # the surface the decision was actually checked against.
                          "classMapDigest": self._class_map_digest(
                              class_map=new_map)},
                spends=spends, components=sorted(turn_names), keys=keys_preview)

        module = self._prepare_module(turn_doc)

        async def _plug() -> None:
            for comp in turn_components:
                name = comp["name"]
                fiber = runtime_mod.plug(
                    driver.root, getattr(module, name),
                    _component_config(driver.ir, driver.config, name))
                driver.fibers[name] = fiber
                await driver._flush()
                if fiber.state == driver.FiberState.LOADING:
                    # an async activation body in flight — settle it exactly as
                    # `_Driver._load` does, so a PENDING/LOADING race cannot leave
                    # the turn half-wired.
                    await asyncio.wait_for(asyncio.shield(fiber), 2)
            await driver._flush()

        # the owner must be the process-global session owner while the turn's
        # frames are BUILT, so each `Frame.__init__` joins its registry; cleared
        # after, exactly as `load` scopes it, so no later stray frame joins.
        #
        # design 460 §2: the plug is the window between STAGE 1 and STAGE 2. A
        # failure here — a plug that raises, or the E-Stop's plug-seam refusal —
        # disposes the turn's already-plugged fibers through the supported
        # `fiber.dispose()` path and, ONLY once that cleanup fully resolves,
        # closes the decision with `admit-abandoned {plug-failed}`, so a halt
        # during admission is a settled decision and never an owed one. If a fiber
        # cannot be disposed the decision is left owed (no terminal record) with
        # the leak made explicit, so recovery does not skip a still-live fiber
        # (issue #644). Nothing is adopted, so the running composition is untouched
        # exactly as the pre-plug gates' refusal leaves it.
        runtime_mod.set_session_owner(self._owner)
        # design 460 §4: open the decision window over the plug so every crossing
        # the turn's activation body journals is tagged with this `decisionId`
        # and, for a fenced crossing, an `ordinal` — the coordinates a fresh
        # process serves a completed fenced crossing by, so it never re-dispatches
        # one on forward recovery. Closed in the `finally` whether the plug
        # settles or raises; a WAL-less session opens no window (nothing to tag).
        if wal is not None and decision_id is not None:
            wal.begin_decision(decision_id)
        try:
            self._run(_plug())
        except BaseException as admit_err:
            retained = self._dispose_turn_fibers(turn_names)
            if wal is not None and decision_id is not None and not retained:
                # cleanup resolved: every plugged fiber was torn down, so the
                # terminal `admit-abandoned` is honest — a halt during admission
                # is a settled decision, never an owed one.
                #
                # design 460 §6.1: the E-Stop's plug-seam refusal (`_estop_check`
                # at the runtime `plug` seam) raises `EstopHalted`. It closes the
                # decision with `admit-abandoned {estop}` rather than `plug-failed`,
                # so a halt DURING admission carries the E-Stop's own reason — the
                # shared ambiguity vocabulary of §6 — and never an owed one on the
                # next `revl recover`. Every other plug failure stays `plug-failed`.
                estop_halt = getattr(runtime_mod, "EstopHalted", ())
                reason = ("estop" if isinstance(admit_err, estop_halt)
                          else "plug-failed")
                wal.record_admit_abandoned(decision_id=decision_id,
                                           reason=reason)
            elif retained:
                # design 460 §2 / issue #644: cleanup is UNRESOLVED — one or more
                # of the turn's plugged fibers could not be torn down and stay in
                # `driver.fibers`, still holding live provisions/effects. Writing
                # `admit-abandoned` here would settle the decision terminally, and
                # forward recovery SKIPS a terminal decision (recovery.py §5), so
                # those live fibers would never be reached again. Leave the
                # decision OWED (its `admit-decided` stands, no terminal record) so
                # recovery still reports it, keep the fibers inspectable, and make
                # the cleanup failure explicit on the preserved admission error
                # rather than masking it behind a false settlement.
                note = ("revl: admission failed AND cleanup is unresolved — "
                        f"{len(retained)} turn fiber(s) retained undisposed in "
                        f"driver.fibers ({', '.join(sorted(retained))}); "
                        "admit-abandoned was NOT recorded, so the decision stays "
                        "owed and forward recovery does not skip the still-live "
                        "fibers (issue #644)")
                try:
                    admit_err.add_note(note)
                except AttributeError:  # pragma: no cover — revl targets py3.11+
                    driver._log("admit", "cleanup-unresolved", note)
            raise
        finally:
            if wal is not None and decision_id is not None:
                wal.end_decision()
            runtime_mod.clear_session_owner()

        # adopt the turn into the live composition: `turn_doc["manifest"]`
        # already describes the WHOLE resulting composition (base + turn), so
        # `_dispose_all`/`_namespace`/load order span both and teardown is
        # residue-free over the union.
        self.ir["components"].extend(turn_components)
        for name, spec in turn_doc["services"].items():
            self.ir["services"].setdefault(name, spec)
        self.ir["manifest"] = turn_doc["manifest"]
        driver.ir = self.ir

        # design 460 §2: STAGE 2. The plug settled and the turn is adopted into the
        # live composition; its activation body ran (or was cut). The runtime holds
        # the turn, so the decision has advanced past the crash window that a bare
        # `decided` would leave ambiguous.
        if wal is not None and decision_id is not None:
            wal.record_admit_applied(decision_id=decision_id,
                                     generation=self._generation,
                                     surface_epoch=self._surface_epoch)

        # the per-generation indexes go live with the widened surface, atomically
        # and in the same order `load` and `swap` install them, so no call is ever
        # decided against a map that predates the keys it is deciding about.
        #
        # #541 (P-4): reuse the `new_map` built above rather than deriving a
        # second `ClassMap` from `self.ir` — the two are identical. `ClassMap` is
        # a pure function of the ir it is handed, `new_map = ClassMap(merged)`,
        # and the adopted `self.ir` now describes exactly the composition
        # `_merged_turn_ir` did (base components + turn, base services with the
        # turn's added by `setdefault`, base externs — the untrusted-author
        # profile forbids the turn declaring its own; manifest = the turn's).
        # Nothing between building `new_map` and here mutates it: the activation
        # and cache-applicability gates only read it. Skipping the rebuild removes
        # the second full-composition class-map walk per turn (the dominant term
        # in the per-turn admit cost), with a byte-identical live map.
        self._class_map = new_map
        # design 460 §3: wiring a turn INSTALLS a new class map (the merged
        # `new_map` above) but does NOT move `_generation` (426 §5.2 keeps an
        # `add` layer generation-stable), so the surface epoch is the only counter
        # that catches a turn's surface change. This is precisely the gap the
        # epoch exists to close.
        self._surface_epoch += 1
        self._install_auto_approve_rules()
        self._install_cache_index(self.ir)
        # invariant 4: the runtime frame check compares a typed `Approval[C]`
        # against the LIVE reach-closure candidate hash. The turn joins the
        # closure of anything it reaches, so re-seed the owner's candidates or a
        # `with a` crossing checks against a hash the generation no longer has.
        if self._owner is not None and self._typed_approval_active(self.ir):
            self._owner.approval_enforced = True
            self._owner.approval_candidates = \
                self._approval_candidate_hashes(self.ir)

        keys: list[str] = []
        for comp in turn_components:
            keys.extend((comp.get("provides") or {}).keys())
        result = tuple(keys)

        # design 460 §2: STAGE 3. The per-generation indexes are installed, so the
        # surface the class map describes matches what is live — the decision is
        # fully committed. `admit-finalized` is the terminal proof forward recovery
        # reads to skip a decision (design 460 §5); its absence is what marks a
        # decision the restart must classify and finish.
        if wal is not None and decision_id is not None:
            wal.record_admit_finalized(decision_id=decision_id,
                                       generation=self._generation,
                                       surface_epoch=self._surface_epoch)
        # §4: record the applied result so a same-process re-wire of the identical
        # turn returns these keys without re-plugging.
        if content_key is not None:
            self._applied_decisions[content_key] = result
        return result

    def _dispose_turn_fibers(self, turn_names: set) -> set:
        """Dispose the fibers a failed turn plug left in `driver.fibers` (design
        460 §2, the `plug-failed` path), through the SUPPORTED runtime disposal
        path — `await fiber.dispose()` then a flush, exactly as
        `_Driver._dispose_all` and `_perform_withdrawal` tear a live fiber down.
        A turn that raised mid-plug may have landed some of its components before
        the failure; leaving those handles in the driver would strand fibers the
        composition never adopted — their provisions/effects stay live while the
        turn is never adopted into the IR, so ordinary IR-ordered disposal can
        never reach them (issue #644).

        Returns the set of names whose disposal did NOT resolve — the fibers left
        (deliberately) in `driver.fibers` because their own `dispose()` raised.
        `_wire_turn` reads this to keep the WAL honest: it records the terminal
        `admit-abandoned` only when this set comes back empty, so a decision is
        never settled while its fibers are still leaking. An empty return means
        every turn fiber was torn down and the terminal settlement is safe.

        Consumers before providers: `driver.fibers` is insertion-ordered and the
        turn's fibers were stored in plug (load) order, so tearing them down in
        the reverse of that order replays inverses LIFO, matching
        `_dispose_all`'s `reversed(_load_order(ir))`.

        Best-effort and never raising — the caller is already unwinding a plug
        failure and must re-raise the original error, not a teardown one. A fiber
        whose own `dispose()` raises is LEFT in `driver.fibers` so its ownership
        stays inspectable rather than being silently dropped undisposed, and its
        name is returned so the caller can withhold terminal settlement."""
        driver = self._driver
        if driver is None:
            return set()

        async def _teardown(fiber) -> None:
            await fiber.dispose()
            await driver._flush()

        # reverse plug (load) order over the driver's own insertion order, kept
        # to the names this turn owns: consumers come down before the providers
        # they reached, the direction `_dispose_all` tears a live composition in.
        retained: set = set()
        ordered = [n for n in reversed(list(driver.fibers)) if n in turn_names]
        for name in ordered:
            fiber = driver.fibers.get(name)
            if fiber is None:
                continue
            try:
                self._run(_teardown(fiber))
            except BaseException:  # noqa: BLE001 — unwinding a plug failure
                # a fiber that could not be torn down stays in `driver.fibers`,
                # inspectable, rather than being dropped as if it were disposed.
                # Report it so `_wire_turn` withholds the terminal settlement
                # while this ownership is still live (issue #644).
                driver._log("admit", "dispose-failed",
                            f"{name}: retained undisposed in driver.fibers "
                            "for inspection (cleanup unresolved)")
                retained.add(name)
                continue
            driver.fibers.pop(name, None)
        return retained

    def _turn_content_key(self, bundle: dict) -> str:
        """The in-process applied-set key for a turn (design 460 §4): a digest of
        the turn's re-admittable content — its sources, its granted set, and the
        LIVE base manifest hash — so the same turn text against the same base is
        one applied decision, and the same text against a different base is not.
        Deliberately free of the WAL seq that the durable `decisionId` carries: the
        in-process dedup must catch a re-wire regardless of where the WAL sits."""
        import json  # noqa: PLC0415 — stdlib
        payload = json.dumps(
            {"sources": bundle.get("sources") or {},
             "granted": sorted(bundle.get("granted") or ()),
             "base": self._base_manifest_hash()},
            sort_keys=True, separators=(",", ":"))
        return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _admission_surface(self) -> dict:
        """The composition an admit is decided against: the running ir, widened in
        order by each turn queued in this call and not yet wired (`admit` queues a
        turn admitted from inside a live call and `_drain_pending_admits` wires
        it when the call returns). With nothing queued this is `self.ir` itself.
        Each queued turn was compiled over the surface before it, so the last
        one's manifest already lists the base and every queued turn, and it is
        the manifest the drain leaves on the session."""
        surface = self.ir or {}
        for queued, _bundle in self._pending_admits:
            surface = self._merged_turn_ir(queued, base=surface)
        return surface

    def _merged_turn_ir(self, turn_doc: dict, *,
                        base: dict | None = None) -> dict:
        """The composition that WILL be live once `turn_doc` is wired: the running
        ir (or `base`, the running ir already widened by the turns queued ahead of
        this one) widened by the turn's components, services and externs, over the
        turn's manifest (which already describes base + turn). A fresh dict over
        fresh containers, so building it cannot mutate the running composition — a
        gate that refuses leaves nothing behind."""
        if base is None:
            base = self.ir or {}
        merged = dict(base)
        merged["components"] = list(base.get("components") or []) \
            + list(turn_doc.get("components") or [])
        services = dict(base.get("services") or {})
        for name, spec in (turn_doc.get("services") or {}).items():
            services.setdefault(name, spec)
        merged["services"] = services
        # the untrusted-author profile forbids the turn declaring an extern of
        # its own, so this is normally the base's set unchanged; folded anyway so
        # the class map never classifies against a missing extern declaration.
        externs = list(base.get("externs") or [])
        known = {e.get("name") for e in externs}
        externs += [e for e in (turn_doc.get("externs") or [])
                    if e.get("name") not in known]
        merged["externs"] = externs
        merged["manifest"] = turn_doc["manifest"]
        return merged

    # -- interaction -------------------------------------------------------

    @_one_turn
    def check_args(self, key: str, method: str, args: list | None = None) -> None:
        """Refuse `args` that do not have the parameter types the service
        declares for `key.method`, naming the method, the parameter and the path
        of the first mismatch (`shapes.keep: b.h is missing`). Returns nothing
        when they conform. `call` runs this on every call by default; an
        embedder whose arguments are values the session returned can pass
        `check=False` there and check only the calls that take data from outside
        with this method (issue #3345)."""
        self._require()
        err = _arg_check.args_error(self.ir, key, method, args)
        if err is not None:
            raise SessionError(err, code="ARGS")

    def call(self, key: str, method: str, args: list | None = None,
             *, raw: bool = False, check: bool = True) -> dict:
        """Invoke a provided service operation on the running composition —
        how an agent actually *tests* what it just loaded.

        `check` (default on) refuses, before the method runs, arguments that do
        not have the declared parameter types (`check_args`); `check=False` hands
        them over as they are.

        `result` is rendered for JSON by `_plain` (best-effort, lossy for an ADT
        / `Result` case, which becomes its `repr`) — the shape the MCP wire and
        the agent-inspection callers want. `raw=True` skips that render and
        returns the live runtime value untouched, for a caller that applies its
        own canonical encoding (the HTTP face's `_encode_value`, which must see
        the native case instance, not its `repr`)."""
        render = (lambda v: v) if raw else _plain
        driver = self._require()
        self._refuse_if_halted("call")   # item 443
        self._refuse_if_paused("call")   # item 473
        namespace = driver._namespace()
        if key not in namespace:
            raise SessionError(f"no provided key {key!r} "
                               f"(provided: {', '.join(sorted(namespace)) or 'none'})")
        service = namespace[key]
        if service is None:
            raise SessionError(_unserved_key_message(driver, key))
        target = getattr(service, method, None)
        if target is None or not callable(target):
            raise SessionError(f"`{key}.{method}` is not callable on the provided value")
        if check:
            self.check_args(key, method, args)

        # item 310: the seam-method cache gate. Active only for a `cache
        # capability`/`external` method under a policy with a ledger — a no-policy
        # session has no authority scope to key an entry on, so the declaration is
        # dynamically inert and every access is a miss (design §enforcement,
        # no-policy decision). `cache pure` is memoized in the emitted body and
        # never reaches here. Non-cache methods leave `cache_active` False and take
        # the byte-for-byte path below.
        cache_spec = self._cache_index.get((key, method))
        cache_class = cache_spec.get("class") if cache_spec else None
        pure_key = None
        if cache_class == "pure_fn":
            # `cache pure`: memoize on the args digest. No ledger interaction (the
            # reach crosses nothing), so it hits in any session, policy or not, and
            # a hit is observationally equivalent to the call (G6: equal args, equal
            # result). Generation-scoped: a swap drops the memo.
            pure_key = (key, method, _session_args_digest(
                args, key, method, "`cache pure` memo"))
            if pure_key in self._cache_pure:
                self._cache_hits += 1
                return {"result": render(self._cache_pure[pure_key]),
                        "trace": [], "cacheHit": True}
        cache_active = (
            cache_class in ("capability_result", "external_effect")
            and self.approval_policy is not None
            and self._class_map is not None)
        entry_key = None
        if cache_active:
            entry_key = (key, method, _session_args_digest(
                args, key, method, "seam cache entry"))
            entry = self._cache_entries.get(entry_key)
            if entry is not None and self._cache_entry_live(entry):
                # LIVE HIT: the seam checks liveness BEFORE it consumes, so a hit
                # skips the consumption a miss performs (design laundering point 2)
                # — no host body runs, no use is spent, no boundary is crossed, so
                # a hit can invalidate nothing. The entry's own liveness IS the
                # authority binding (its recorded grant must still be live, or its
                # covering approval's ttl unlapsed), so a hit cannot launder
                # authority: an access whose recorded authority has died takes the
                # miss path below and is refused exactly as an uncached call.
                self._cache_hits += 1
                self._record_cache_hit(key, method, entry)
                return {"result": render(entry["value"]), "trace": [],
                        "cacheHit": True}
            # MISS: fall through to today's consume-before-fire path, then store.

        # item 246: the auto-approve decision, at the single chokepoint every
        # internal re-invocation passes through — `replay_forward` re-invokes
        # `self.call(...)`, so a class-(c) replayed step is refused here exactly as
        # a fresh one (Fix 2, exit test 13). class none/(a)/(b) proceed and are
        # counted; class (c) consumes a standing approval or raises the ticket.
        # A no-policy session never enters this (returns immediately). item 310:
        # `decision` records which authority the miss consumed, so the stored entry
        # binds to THAT grant/approval (not any that could have covered).
        decision: dict | None = {} if cache_active else None
        spends: list = []
        self._approval_decide_call(key, method, args, record=decision,
                                   spends=spends)
        # issue #1738: the call is decided and about to cross, so it counts
        # toward the loop axes now, policy or not.
        self._loop_axes.record_call(self._loop_call_class(key, method))

        async def invoke():
            result = target(*(args or []))
            if hasattr(result, "__await__"):
                result = await result
            await driver._flush()
            return result

        # tag whatever this call accumulates with the invocation that caused
        # it — that provenance is what makes forward replay expressible
        if self.recorder is not None:
            self.recorder.set_origin({"phase": "call", "key": key,
                                      "method": method, "args": list(args or [])})
        # item 245/246-F2: the session owner must be the process-global owner
        # WHILE the call runs, so any Frame a spawn-in-call builds captures a live
        # owner at `Frame.__init__` and joins its live-frame registry — the
        # commit/abort gate target and the runtime class-(c) crossing check.
        # Without it a frame created during the call captures a cleared ambient
        # owner (None) and takes the fail-open path (an unchecked class-(c)
        # crossing + a lost revert), the sibling of the swap-owner bug. Scoped
        # exactly as `load` and `_wire_turn` scope it: installed here, cleared in
        # the finally, so no later stray frame joins this session's registry.
        runtime_mod = driver.runtime
        runtime_mod.set_session_owner(self._owner)
        # issue #3426: install this session's memory bound on the live module
        # for the duration of the call, scoped exactly like the session owner
        # above — one session drives at a time (issue #3380), so the
        # module-level slot is safe, and it is restored in the finally whether
        # the call returns or faults. A call whose builder would pass the
        # bound raises the module's `_RevlMemoryBoundError` (a MemoryError)
        # instead of allocating; a session with no bound configured leaves the
        # slot at [None, None], and every check passes, exactly as before.
        module = self._module
        bound_slot = getattr(module, "_REVL_MEMORY_BOUND", None)
        prev_bound = list(bound_slot) if bound_slot is not None else None
        if bound_slot is not None:
            bound_slot[:] = [self._max_text, self._max_list]
        try:
            result = self._run(invoke())
        finally:
            if bound_slot is not None:
                bound_slot[:] = prev_bound
            runtime_mod.clear_session_owner()
            if self.recorder is not None:
                self.recorder.activation_origin()
        # issue #1781: the crossing returned, so each spend that authorized it
        # gets its emission record (a raise above leaves the spend unmatched)
        if spends:
            self._record_spend_emissions(spends)
        # item 330: a per-turn source admitted through the in-language crossing
        # DURING this call was queued (the loop was busy); wire it now the call
        # has returned and the loop is free — the turn's keys become callable and
        # its crossings are already governed by this session's 245 frame.
        self._drain_pending_admits()
        # item 310: store the miss result. A `cache pure` result is memoized
        # unconditionally (no authority); a capability/external result is stored
        # scoped to the authority the miss consumed.
        if pure_key is not None:
            self._cache_pure[pure_key] = result
        if cache_active and entry_key is not None:
            self._cache_store(entry_key, result, cache_spec, decision)
        # item 310: fire `invalidated_by` for any subscribed token this call
        # crossed, BEFORE the result is delivered — the write and the invalidation
        # ride the same order, so a session never reads its own stale write
        # (design §invalidated_by). Guarded on the subscribed-token set, so a
        # composition with no `invalidated_by` clause is byte-identical.
        if self._cache_inval_tokens:
            self._fire_cache_invalidations(key, method)
        return {"result": render(result), "trace": driver.drain_events()}

    # -- issue #1708: the one-call tool-loop entry point ---------------------

    def act(self, key: str, method: str, args: list | None = None) -> dict:
        """Run one proposed agent action through the gate in one call (issue
        #1708): classify it, then execute it (class none/(a), or (c) under a
        standing approval), defer it (class (b)), or ticket it (an unapproved
        class (c), nothing fired). Every outcome is recorded as a receipt in
        `self._actions`, which the commit manifest lists.

        Returns `{class, outcome, receipt, residue}`. An unapproved class (c)
        raises `ApprovalRequired` with `receipt` set on it, so every surface
        shapes the ticket two-step as it does for `call`. `residue` names the
        crossings this action fired that no inverse can take back: an abort or a
        rewind leaves them behind."""
        self._require()
        if self.approval_policy is None or self._class_map is None:
            raise SessionError(
                "acting needs the approval gate, which classifies the action: "
                "serve with `--approval-policy auto` (issue #1708). Use "
                "revl_call to invoke an operation with no gate")
        reach = self._class_map.classify_call(key, method)
        receipt = {"seq": len(self._actions), "key": key, "method": method,
                   "argsDigest": _session_args_digest(args, key, method,
                                                     "action receipt"),
                   "class": reach["class"] if reach is not None else None}
        before = self._act_marks()
        call = {"key": key, "method": method, "args": copy.deepcopy(args or []),
                "generation": self._generation}
        acted = True
        try:
            out = self.call(key, method, args)
        except (ApprovalRequired, ApprovalRefused) as exc:
            self._act_held(receipt, exc)
            raise
        except SessionError:
            acted = False              # refused before anything ran
            raise
        except Exception as exc:       # the operation raised after the gate
            self._act_raised(receipt, exc, before, reach)
            raise
        finally:
            if acted:
                self._act_calls.append(call)
        return self._act_done(receipt, before, reach, out)

    def counterfactual(self, at: int, *, replace: dict | None = None,
                       insert: dict | None = None, drop: bool = False) -> dict:
        """What the gate would have decided had the agent acted differently at
        action `at` (issue #1752): one action replaced, inserted or dropped,
        both arms decided by the gate's pure parts over this session's `act`
        log, and the divergence between them. Nothing runs and the session is
        not touched (`revl.mcp.counterfactual_act`)."""
        from . import counterfactual_act as _cf  # noqa: PLC0415
        self._require()
        if self._class_map is None or not self._act_calls:
            raise SessionError(
                "a counterfactual is asked of this session's revl_act log, and "
                "there is none: act through revl_act under the approval gate "
                "first (issue #1752)")
        if any(c["generation"] != self._generation for c in self._act_calls):
            raise SessionError(
                "the composition was swapped after some of these actions, so "
                "they were decided under a class map that is no longer live; "
                "a counterfactual across a swap is not supported (issue #1752)")
        calls = [{k: c[k] for k in ("key", "method", "args")}
                 for c in self._act_calls]
        try:
            out = _cf.report(self._class_map, calls, self._actions,
                             self._act_approvals, at,
                             record_values=self.approval_record_values,
                             replace=replace, insert=insert, drop=drop)
        except _cf.CounterfactualActError as error:
            raise SessionError(str(error)) from None
        out["standingGrantsMinted"] = self._act_grants
        return out

    def _act_held(self, receipt: dict, exc) -> None:
        """Record a class-(c) action the gate held: a ticket, or an operator's
        no. Nothing fired. The receipt rides on a ticket's exception, so the
        surface that shapes the two-step can return it."""
        refused = isinstance(exc, ApprovalRefused)
        receipt.update(outcome="refused" if refused else "ticket",
                       ticket=exc.ticket.get("hash"))
        self._actions.append(receipt)
        exc.receipt = dict(receipt)

    def _act_raised(self, receipt: dict, exc: Exception, before: dict,
                    reach: dict | None) -> None:
        receipt.update(outcome="raised", error=f"{type(exc).__name__}: {exc}",
                       **self._act_evidence(before))
        receipt["residue"] = self._act_residue(
            reach, "irreversible: may have fired before the call raised")
        self._actions.append(receipt)

    def _act_done(self, receipt: dict, before: dict, reach: dict | None,
                  out: dict) -> dict:
        outcome = "deferred" if receipt["class"] == "b" else "executed"
        residue = self._act_residue(reach) if outcome == "executed" else []
        receipt.update(outcome=outcome, **self._act_evidence(before),
                       residue=residue)
        self._actions.append(receipt)
        return {"class": receipt["class"], "outcome": outcome,
                "receipt": dict(receipt), "residue": residue,
                "result": out["result"], "trace": out["trace"]}

    def _act_marks(self) -> dict:
        """What the gate holds before an action: the witnessed entries' ids and
        the length of the deferral queue."""
        owner = self._owner
        if owner is None:
            return {"witnessed": set(), "deferred": 0}
        effects = owner.witness_snapshot(self._generation).effects
        return {"witnessed": {e.id for e in effects},
                "deferred": len(owner.manifest()["deferred"])}

    def _act_evidence(self, before: dict) -> dict:
        """The receipt's evidence: each witnessed entry the action registered,
        named with its inverse and the WAL record it is durable in, and each
        crossing it queued for commit."""
        owner = self._owner
        if owner is None:
            return {"witnessed": [], "deferred": []}
        witnessed = [
            {"id": e.id, "inverse": e.method, "walSeq": e.seq,
             "revision": e.revision, "status": e.status}
            for e in owner.witness_snapshot(self._generation).effects
            if e.id not in before["witnessed"]]
        deferred = [{"group": d["group"], "receiver": d.get("receiver"),
                     "method": d.get("method")}
                    for d in owner.manifest()["deferred"][before["deferred"]:]]
        return {"witnessed": witnessed, "deferred": deferred}

    @staticmethod
    def _act_residue(reach: dict | None,
                     reason: str = "irreversible: fired with no checked "
                                   "inverse") -> list:
        """The class-(c) crossings an executed action fired: the ones no inverse
        takes back."""
        if reach is None:
            return []
        residue = []
        for crossing in reach.get("crossings") or ():
            if crossing.get("actionClass") != "c":
                continue
            name = crossing.get("name") or (
                f"{crossing.get('key')}.{crossing.get('method')}"
                if crossing.get("kind") == "emission"
                else crossing.get("capability"))
            residue.append({"crossing": name, "kind": crossing.get("kind"),
                            "component": crossing.get("component"),
                            "reason": reason})
        return residue

    # -- item 310: the seam-method cache entry store ------------------------

    def _grant_live_by_id(self, request_id: str, now: int) -> bool:
        """Whether the standing grant `request_id` recorded on a cache entry is
        still live: present, un-revoked, un-exhausted (`_consume_grant` sets
        `consumed` when uses hit zero), and unexpired. A one-use grant consumed by
        the miss is dead here, so it yields one miss and zero hits (design: no
        residue of authority)."""
        for g in self._grants:
            if g["requestId"] != request_id:
                continue
            if g.get("consumed") or g.get("revoked"):
                return False
            if self._expired(g, now):
                return False
            return True
        return False

    def _cache_entry_live(self, entry: dict) -> bool:
        """Whether a cache entry may still answer — the check the seam runs on
        EVERY access, hit or miss. An entry dies at the FIRST of: a generation
        change, its ttl lapsing, its covering approval's ttl lapsing (for an
        approval-required token — the consumed flag is deliberately NOT consulted,
        design §single-use approvals), an `invalidated_by` token crossing since it
        was born, or its recorded grant dying (revocation / exhaustion / expiry).
        Past any line the access is a miss and re-crosses under full authority."""
        if entry["generation"] != self._generation:
            return False
        now = self._now_ms()
        if self._expired(entry, now):
            return False
        # the covering approval's deadline is a SECOND, independent one on the
        # same dict, so it latches under its own key (roadmap 427 F8).
        if self._expired(entry, now, field="approvalExpiresAt",
                         latch="approvalExpiredAt"):
            return False
        for token, epoch in (entry.get("invalEpochs") or {}).items():
            if self._cache_inval_epoch.get(token, 0) != epoch:
                return False
        for rid in entry.get("grantIds") or ():
            if not self._grant_live_by_id(rid, now):
                return False
        return True

    def _cache_store(self, entry_key: tuple, value, cache_spec: dict,
                     decision: dict | None) -> None:
        """Store a miss result, scoped to the authority the miss consumed. A
        capability/external entry with NO consumed grant or approval has no
        authority scope to be keyed on or to die with — an ambient store the
        laundering section forbids — so it is NOT stored (fail closed into
        correctness). The ttl `expiresAt` and the `invalidated_by` epoch snapshot
        are captured here so the liveness check reads a fixed floor."""
        scope = (decision or {}).get("scope")
        grant_ids: list = []
        approval_expires = None
        if scope is not None:
            kind, val = scope
            if kind == "grants":
                grant_ids = list(val)
            elif kind == "approval":
                approval_expires = (decision or {}).get("approvalExpiresAt")
        if not grant_ids and approval_expires is None:
            # no authority scope (an off-crossing class-none/(a)/(b) result, or a
            # scope the miss did not consume): an unscoped entry is the ambient
            # store the design forbids — leave it uncached, dynamically inert.
            return
        now = self._now_ms()
        ttl_ms = cache_spec.get("ttl_ms")
        expires_at = (now + ttl_ms) if ttl_ms is not None else None
        tokens = cache_spec.get("invalidated_by") or []
        inval_epochs = {tok: self._cache_inval_epoch.get(tok, 0) for tok in tokens}
        self._cache_entries[entry_key] = {
            "value": value,
            "generation": self._generation,
            "grantIds": grant_ids,
            "approvalExpiresAt": approval_expires,
            "expiresAt": expires_at,
            "invalEpochs": inval_epochs,
        }

    def _fire_cache_invalidations(self, key: str, method: str) -> None:
        """When a call crosses a subscribed `invalidated_by` token, bump that
        token's epoch so every entry declaring it is a miss on its next access
        (single-process, WAL-ordered — design §invalidated_by). A crossing of a
        wider token invalidates a narrower subscription (the item-294 order)."""
        if self._class_map is None:
            return
        reach = self._class_map.classify_call(key, method)
        if reach is None:
            return
        crossed = reach.get("capabilities") or set()
        if not crossed:
            return
        from .approval import _cap_covers  # noqa: PLC0415
        for token in self._cache_inval_tokens:
            if any(_cap_covers(cap, token) for cap in crossed):
                self._cache_inval_epoch[token] = \
                    self._cache_inval_epoch.get(token, 0) + 1

    def _record_cache_hit(self, key: str, method: str, entry: dict) -> None:
        """Write a WAL record naming the hit and the miss crossing it re-delivers
        (design laundering point 5: hits are on the record). Best-effort — a
        session with no WAL still counts the hit in `state()` (the `cacheHits`
        counter), it just has no durable audit line. The record names the
        recorded grant ids the entry's liveness is bound to, so the audit joins
        the hit to the same authority a miss would have consumed."""
        wal = self._approval_wal()
        if wal is None:
            return
        recorder = getattr(wal, "record_cache_hit", None)
        if callable(recorder):
            recorder(key=key, method=method,
                     grant_ids=entry.get("grantIds") or [])

    def _drain_pending_admits(self) -> None:
        """Wire every turn admitted (and queued) during the call that just
        returned. Kept off the hot path: a session that never admits has an empty
        queue and pays nothing.

        The queue is taken before wiring, so an `ApprovalRequired` from the
        turn's activation gate leaves NOTHING queued: nothing was wired and
        nothing fired, and the caller re-admits after answering the ticket (the
        retry then consumes the standing approval). Re-queuing instead would
        double-wire the turn on that retry."""
        if not self._pending_admits:
            return
        pending, self._pending_admits = self._pending_admits, []
        for turn_doc, bundle in pending:
            self._wire_turn(turn_doc, bundle=bundle)

    # -- the auto-approve policy (roadmap item 246) ------------------------

    def _build_class_map(self, ir: dict):
        """The per-generation class map, or None when the policy is off. Derived
        from the CHECKED effect facts (`query.Composition` + the emission fixed
        point), activation scopes included — never the advisory schema walk
        (Decision 2, Fix 10)."""
        if self.approval_policy is None:
            return None
        from .approval import ClassMap  # noqa: PLC0415 — lazy, no cordis
        return ClassMap(ir)

    # -- item 310: the seam-method cache index + entry store ----------------

    def _build_cache_index(self, ir: dict) -> dict:
        """`(key, method) -> cache IR descriptor` for every provided seam method
        that declares `cache` (item 310). Walks the components' `provide` steps
        (key -> service) and reads the descriptor off the service-method interface
        (`ir["services"][svc]["methods"][m]["cache"]`), so every provider of a
        `cache`-declaring method inherits the same contract. Empty for any
        composition with no `cache` clause, so the seam is byte-identical."""
        services = ir.get("services") or {}
        index: dict = {}

        def walk(node) -> None:
            if isinstance(node, dict):
                if node.get("step") == "provide":
                    key = node.get("name")
                    svc = services.get(node.get("service")) or {}
                    methods = svc.get("methods") or {}
                    for mname, spec in methods.items():
                        cache = spec.get("cache")
                        if cache is not None:
                            index[(key, mname)] = cache
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(ir.get("components") or [])
        return index

    def _check_cache_applicability(self, ir: dict, class_map) -> None:
        """Surface H (item 310): refuse a `cache`-declaring seam method whose
        PROVIDER CLOSURE is not cacheable, BEFORE the generation is committed.

        The compile-time admission checks see only the declaring method's
        declared reach shape; the clause is an interface contract every provider
        inherits, so what the cached reach actually crosses is a fact about the
        linked composition. Called from `load` (pre-boot), `swap` (pre-teardown,
        next to the activation gate) and `_wire_turn` (pre-plug) — never after a
        generation is committed, so a refusal never leaves a half-installed
        index. Inert for a composition that declares no `cache`."""
        index = self._build_cache_index(ir)
        if not index:
            return
        from .approval import (ClassMap,  # noqa: PLC0415
                               cache_applicability_refusal)
        # the class map is None when no approval policy is configured, but the
        # fold is not a policy gate: `cache pure` memoizes in every session (the
        # no-policy inertness rule covers the ENTRY STORE, not applicability), so
        # an uncacheable reach must refuse off-policy too. Built here, only for a
        # composition that actually declares `cache`.
        problem = cache_applicability_refusal(
            class_map if class_map is not None else ClassMap(ir), index)
        if problem is not None:
            raise SessionError(problem)

    def _install_cache_index(self, ir: dict) -> None:
        """Rebuild the per-generation cache index and drop every entry from the
        prior generation (a generation change is itself a liveness event, design
        laundering point 3). Called next to the class-map rebuild at load/swap."""
        self._cache_index = self._build_cache_index(ir)
        self._cache_entries = {}
        self._cache_pure = {}
        self._cache_inval_epoch = {}
        self._cache_inval_tokens = set()
        for cache in self._cache_index.values():
            for token in cache.get("invalidated_by") or ():
                self._cache_inval_tokens.add(token)

    def _approval_wal(self):
        """The session's OPEN WAL, when recording (an enabled policy requires
        one, and `load` now opens it). None otherwise — the in-memory ledger
        still binds, but a policy load without recording is refused up front, so
        during a live policy session this is never None.

        A CLOSED log answers None too. `commit_confirm` stamps
        `activation-complete` and closes (`_commit_wal`) and `abort` closes
        (`_close_wal`); both are immediately followed by `_reset`, so no crossing
        can follow and nothing is left unrecorded — but `self.recorder` survives
        the reset, so without this check a stray later write would append past a
        terminal marker or raise `ReplayError` from inside a consume. Failing
        during a spend is the worst failure mode available: the gate has already
        decided and the effect is in flight. A closed log is not a durable sink,
        so it reads as absent."""
        wal = self.recorder.wal if self.recorder is not None else None
        if wal is None or not getattr(wal, "is_open", True):
            return None
        return wal

    def _operator_token(self) -> str:
        """The bound operator identity (item 55) attributed to a grant, so the
        distiller (item 251) can require every grant of a shape to share one
        author. Empty when no operator profile is bound."""
        op = getattr(self, "operator", None)
        return getattr(op, "token", "") if op is not None else ""

    def _wal_ledger_records(self) -> list:
        """Every record currently flushed to the approval WAL file (item 251 Slice
        3, the time axis). The WAL outlives a session and, when successive sessions
        share a path, accumulates their `approval-granted` / `distillation-applied`
        records side by side, so this is the CROSS-session ledger the
        prompts-per-session series and `distillationImpact` fold over - not the
        in-memory `_approval_records`, which resets each session. Empty (never an
        error) when no WAL is open or the file is unreadable: the metric degrades
        to a single-session view rather than failing `state()`."""
        wal = self._approval_wal()
        path = getattr(wal, "path", None)
        if path is None:
            return []
        import os  # noqa: PLC0415 — stdlib
        if not os.path.exists(path):
            return []
        try:
            return replay_module().WriteAheadLog.read(path)["records"]
        except Exception:  # noqa: BLE001 — a metric never crashes state()
            return []

    def _distillation_ledger_fields(self, ticket: dict,
                                    operator: str | None = None) -> dict:
        """The item-251 shape-key fields a grant record carries so the distiller
        folds it (design §1.1, §2.1): the crossing's realm, its bound resource
        valuations (`resourceScopes`, the registered-resource projection the N1
        fix binds at ticket time), the resource-bound `classCCapabilities`, the
        recorded post-endorsement `taintOrigins`, and the attributed operator. Only
        present-on-the-ticket fields are copied, so a bare crossing records exactly
        as before plus the realm and operator.

        Roadmap 425 F3 / 427 F5 — the DURABILITY boundary, and the one knob over
        it. This record is the only sink in the approval path that OUTLIVES the
        decision: `record_approval_granted` appends it to a cross-session WAL file
        in the user's state directory, plaintext at rest, read back later by the
        distiller and by another session. The ticket is ephemeral by comparison,
        and it keeps the real value either way — an operator cannot answer a prompt
        that hides the target, and on a fresh call the value is the caller's own,
        just sent.

        `approval_record_values` is the operator's answer to "may an approved
        crossing's CALLER-SUPPLIED resource value be written down forever?":

          * `bound` (the default, and what shipped): yes. This is item 251's N1 —
            the ledger records the destination that actually crossed, which is what
            lets a distilled rule name a target instead of comparing an opaque
            `argsDigest`. Flipping this default would silently disable N1 for the
            common case, since most resource targets ARE caller arguments.
          * `withheld`: no. A valuation the ticket marked caller-supplied
            (`resourceScopesFromCallerArgs`) records as `None` — the
            "resource-bearing but UNRECORDED" shape `distill._project_resource`
            already understands and already FAILS CLOSED on — and its bound
            spelling drops back to the bare token in `classCCapabilities`. The cost
            is exact and worth stating: a series of approvals whose target came
            from a caller argument can no longer fold into a distilled standing
            rule. Author-written string LITERALS are never withheld — a literal is
            in the source already and discloses nothing about the caller — so a
            literal-targeted crossing distills identically under both modes.

        `operator` names the identity the grant is attributed to. It defaults to
        the session's bound operator, which is who answers an ordinary prompt; the
        multi-party path (roadmap item 471) passes the approver whose vote closed
        the quorum, so the record names the human who decided rather than the
        session's identity, and an override passes the operator who exercised it.

        What is NOT on offer is recording a placeholder. That would be worse than
        the leak: every distinct target would fold to one shape and a rule minted
        over it would cover all of them, the over-authorization
        `mint_standing_grant` already refuses a placeholder-scoped grant for.
        """
        fields: dict = {"realm": ticket.get("realm", ""),
                        "operator": (operator if operator is not None
                                     else self._operator_token()),
                        # item 251 Slice 3: the grant's session (invariant 5) so
                        # the WAL, read back across sessions sharing a path, groups
                        # the per-session prompt series the time axis folds (§4).
                        "session": self._session_id}
        from_caller = (set(ticket.get("resourceScopesFromCallerArgs") or ())
                       if self.approval_record_values == "withheld" else set())
        scopes = ticket.get("resourceScopes") or {}
        # the spellings that carry a caller value, so the bound form is dropped
        # from BOTH channels: `_project_resource` reads an inline-parameterised
        # `classCCapabilities` entry in preference to the `resourceScopes` map,
        # so redacting only the map would leave the value in the other one.
        withheld = {scopes[t] for t in from_caller if t in scopes}
        if ticket.get("classCCapabilities"):
            fields["classCCapabilities"] = sorted(
                cap_order.parse_stored_cap(cap).token if cap in withheld else cap
                for cap in ticket["classCCapabilities"])
        if scopes:
            fields["resourceScopes"] = {
                token: (None if token in from_caller else spelling)
                for token, spelling in scopes.items()}
        if ticket.get("taintOrigins"):
            fields["taintOrigins"] = ticket["taintOrigins"]
        return fields

    def _find_standing_approval(self, ticket: dict):
        """The first unconsumed ledger entry that covers this ticket: same ticket
        hash, same reach-closure candidate hash against the LIVE generation, same
        component (invariants 2/4/5). A swap that changed the closure recomputes a
        different candidate hash, so a stale token fails here with no revocation
        bookkeeping.

        Issue #3216: and the same PROPOSER. An entry is spendable only by an
        identity it was minted for (`proposers`, the raisers of the round the
        yes answered), so an operator sending the byte-identical call another
        operator's ticket was approved for gets a ticket of its own. An entry
        that names no proposers is spendable by nobody (fail closed)."""
        caller = self._operator_token()
        for entry in self._ledger:
            if entry["consumed"]:
                continue
            if caller not in (entry.get("proposers") or ()):
                continue  # minted for another operator's asking of it
            if entry["hash"] != ticket["hash"]:
                continue
            if entry["candidateHash"] != ticket["candidateHash"]:
                continue  # candidate-invalidates: the closure changed under it
            if entry["component"] != ticket["component"]:
                continue  # non-replayable: minted for another component
            if self._expired(entry):
                continue  # expiring: checked at the crossing, not at mint (inv. 3)
            return entry
        return None

    def _now_ms(self) -> int:
        """The session clock in ms (item 246, invariant 3; roadmap 427 F8).

        Epoch-milliseconds, but NOT a bare `time.time()` read. Two properties the
        expiry checks depend on:

        * MONOTONIC-ANCHORED. The wall clock is sampled ONCE (the anchor); every
          later reading is that sample plus the elapsed `time.monotonic_ns()`,
          which is immune to a settimeofday, an NTP step and a DST/timezone
          change. So the ms a grant's `expiresAt` was computed against and the ms
          it is checked against advance at the same rate no matter what the
          machine's notion of "now" does in between.
        * RATCHETED. The reading is clamped to a high-water floor, so it never
          decreases — including through the INJECTED clock, which stays injectable
          for tests but cannot be used to wind time back. An injectable clock that
          can rewind is a grant-resurrection primitive; every test that has ever
          used it only ever advanced.

        The floor is the second half of the fix, not the whole of it: it stops a
        REREAD from going backwards, while `_expired`'s dead latch stops an
        already-observed expiry from being reopened at all. Both are needed —
        without the latch a grant checked before its expiry and again after a
        rewind-plus-genuine-advance would still be live in the window between.
        """
        anchor = getattr(self, "_clock_anchor", None)
        clock = getattr(self, "_clock_ms", None)
        if clock is not None:
            reading = int(clock())
        else:
            import time  # noqa: PLC0415
            if anchor is None:
                anchor = (int(time.time() * 1000), time.monotonic_ns())
                self._clock_anchor = anchor
            wall_ms, mono_ns = anchor
            reading = wall_ms + (time.monotonic_ns() - mono_ns) // 1_000_000
        floor = getattr(self, "_clock_floor_ms", 0)
        if reading < floor:
            return floor          # a rewind reads as "no time passed", never less
        self._clock_floor_ms = reading
        return reading

    # roadmap 427 F8: the dead latch. Every expiry site goes through here.
    def _expired(self, record: dict, now: int | None = None, *,
                 field: str = "expiresAt", latch: str = "expiredAt") -> bool:
        """Whether `record` is past `field`, LATCHING the answer the first time it
        is yes (roadmap 427 F8).

        A bare `now > exp` test is a re-derivation: it asks the clock again on
        every crossing, so anything that moves the clock below `exp` makes a dead
        grant live again for its remaining uses. Death is not a function of the
        current time — it is an event, and this records it. Once the record
        carries `expiredAt` no later reading of any clock, injected or not,
        revives it: the check short-circuits on the latch before it ever looks at
        `now`. `field`/`latch` are parameters only because a cache entry carries
        two independent deadlines (its own ttl and its covering approval's).

        The latch is in-memory, which is exactly its scope: grants, ledger entries
        and distilled rules are session-scoped (invariant 5) and none of them
        survives a restart, so there is no expired record for a later process to
        resurrect."""
        if record.get(latch) is not None:
            return True
        exp = record.get(field)
        if exp is None:
            return False
        if now is None:
            now = self._now_ms()
        if now > exp:
            record[latch] = now
            return True
        return False

    def _consume_approval(self, entry: dict) -> int:
        """Spend the token durably BEFORE the crossing fires (Decision 3,
        consume-before-fire). A crash between the spend and the fire leaves
        consumed-but-unfired: fail-closed, a fresh approval is demanded."""
        entry["consumed"] = True
        use = self._next_spend_use(entry["requestId"])
        wal = self._approval_wal()
        if wal is not None:
            wal.record_approval_consumed(entry["requestId"], use=use)
        self._mint_admission_receipt(entry)
        return use

    def _next_spend_use(self, request_id: str) -> int:
        """The 1-based index of the spend about to be recorded for `request_id`
        (issue #1781)."""
        use = self._spend_uses.get(request_id, 0) + 1
        self._spend_uses[request_id] = use
        return use

    def _record_spend_emissions(self, spends: list) -> None:
        """After the crossing a per-call spend authorized has returned, write
        one `approval-emission` per spend, naming the same `requestId` and `use`
        as its `approval-consumed` (issue #1781). Not called when the call
        raised: that spend stays unmatched on the record, which reads as owed
        or ambiguous, never as fired."""
        wal = self._approval_wal()
        if wal is None:
            return
        for spend in spends:
            wal.record_approval_emission(spend["requestId"], spend["capability"],
                                         spend["component"], use=spend["use"])

    # -- item 204: the two-phase spend the activation gate walks under --------
    #
    # `_consume_approval` / `_consume_grant` / `_consume_auto_rule` above are the
    # one-shot spend every per-call crossing uses: decide, spend, fire, with
    # nothing between them. The activation gate cannot use it, because it decides
    # for EVERY activation body before ANY of them fires and any one of them can
    # refuse — so a one-shot spend there charges the operator for an attempt that
    # never boots. These three split that spend in half at exactly the line
    # between what can be taken back and what cannot.
    #
    # `_reserve_spend` does the IN-MEMORY half: the record is marked spent
    # (`consumed`, or one use decremented) so that for the rest of the walk it is
    # invisible to `_find_standing_approval`, `_live_grant_for` and
    # `_auto_rule_covers` exactly as a real spend would make it. That is the
    # property that keeps the walk honest: a reservation only ever makes
    # authority SCARCER, never more available, so two activation bodies can never
    # both be covered by one single-use token or by the last use of one grant.
    # `_commit_spends` does the DURABLE half — the `approval-consumed` WAL record
    # and the spend counters — and `_release_spends` undoes the in-memory half.
    #
    # Why an abandoned reservation cannot leak authority:
    #   * the walk is straight-line synchronous Python with no `await`, no
    #     callback and no reentrancy, and it runs before the generation is
    #     plugged, so NO crossing can fire between a reservation and its commit
    #     or release — there is no window in which a reserved token is spendable;
    #   * every exit from the walk is covered: cleared -> commit, refused ->
    #     release then raise, any other exception -> release then re-raise;
    #   * a release restores exactly the fields the reservation wrote and writes
    #     nothing durable, so the ledger after an abandoned walk is the ledger
    #     before it. A token that survives an abandoned walk is one that was
    #     never spent, and it is still spendable exactly ONCE, at one crossing —
    #     which is the invariant, not a hole in it;
    #   * a release never touches the `expiredAt` / `suspended` LATCHES those
    #     finders may set while deciding. Death is an event (F8): a walk that
    #     observed a record dead leaves it dead.
    # A crash mid-walk loses the whole reservation set with the process — the
    # ledger is session-scoped and durable only through the WAL, and no WAL
    # record is written until commit, so the restart re-asks. Fail-closed.

    def _reserve_spend(self, kind: str, record: dict) -> dict:
        """Earmark `record` (kind `"approval"`, `"grant"` or `"auto"`) for a spend
        this walk has not committed. Applies the in-memory half of the matching
        `_consume_*` and returns the release token that undoes it."""
        release = {"kind": kind, "record": record,
                   "consumed": record.get("consumed", False),
                   "remainingUses": record.get("remainingUses")}
        if kind == "approval":
            record["consumed"] = True          # single-use (Decision 3)
        else:
            remaining = record.get("remainingUses")
            if remaining is not None:          # uses-bounded grant / rule
                record["remainingUses"] = remaining - 1
                if record["remainingUses"] <= 0:
                    record["consumed"] = True
        return release

    def _release_spends(self, plan: list) -> None:
        """Undo every reservation in `plan`, newest first, and empty it. Nothing
        durable was written for a reservation, so this leaves the records exactly
        as the walk found them (bar the one-way expiry/suspend latches, which are
        deliberately not rolled back)."""
        for release in reversed(plan):
            record = release["record"]
            record["consumed"] = release["consumed"]
            if release["kind"] != "approval":
                record["remainingUses"] = release["remainingUses"]
        plan.clear()

    def _persist_auto_spend(self, entry: dict) -> None:
        """Write a distilled rule's post-spend counters back into `_auto_spend`,
        the budget's PERSISTENT home (`_install_auto_approve_rules` re-reads it on
        every generation). BOTH spend paths must call this: the per-call one
        (`_consume_auto_rule`) and the activation gate's two-phase one
        (`_reserve_spend` then `_commit_spends`).

        The reason is that `_auto_rules` is DERIVED state, rebuilt from
        `_auto_spend` on every materialization, while `_ledger` and `_grants`,
        the other two arms of the same two-phase path, are durable. A spend that
        only mutates the derived entry is discarded by the next
        re-materialization, which re-arms a rule the operator had exhausted: the
        `approval-consumed` record is durable while the counter it records is
        not. That is the item-498 defect, and the activation path was the arm the
        item-498 fix did not reach."""
        spend = self._auto_spend.get(entry.get("key"))
        if spend is not None:
            spend["remainingUses"] = entry["remainingUses"]
            spend["consumed"] = entry["consumed"]

    def _commit_spends(self, plan: list, spent_out: list | None = None) -> None:
        """Make every reservation in `plan` real: the durable `approval-consumed`
        record and the spend counters the one-shot `_consume_*` helpers write.
        Called only once the walk has cleared, and still before any crossing
        fires, so consume-before-fire holds for each spend in the set.

        The counters are the ones the reservation already applied IN PLACE, so
        every arm has to land on the structure that outlives the generation:
        `_ledger` (`approval`) and `_grants` (`grant`) are durable, but
        `_auto_rules` is derived, so the `auto` arm persists through
        `_persist_auto_spend` exactly as the per-call path does.

        `spent_out` (design 460 §2.1, additive out-param) is filled in place with
        the `requestId` of every spend this call committed, so `_wire_turn` can
        name them in the `admit-decided` record's `spends` block. Default `None`
        keeps every existing caller byte-identical."""
        wal = self._approval_wal()
        for release in plan:
            record = release["record"]
            if release["kind"] == "grant":
                self._grants_consumed += 1
            elif release["kind"] == "auto":
                self._auto_consumed += 1
                self._persist_auto_spend(record)
            use = self._next_spend_use(record["requestId"])
            if wal is not None:
                wal.record_approval_consumed(record["requestId"], use=use,
                                             scope="activation")
            if release["kind"] == "approval":
                # item 471 Slice 2: the activation gate's two-phase spend is a
                # spend, so it mints the admission receipt too. Without this the
                # ONE path that admits a quorum-gated `effect lease` would be the
                # one path with no receipt behind it.
                self._mint_admission_receipt(record)
            if spent_out is not None:
                spent_out.append(record["requestId"])
        plan.clear()

    def _count_posture(self, action_class: str | None) -> None:
        """Count a decided boundary call by posture (Decision 6). Class none is
        not a boundary call — it stays out of every bucket and the percent
        denominator."""
        owner = self._owner
        if owner is None or action_class is None:
            return
        bucket = {"a": "silent", "b": "atCommit", "c": "prompted"}.get(action_class)
        if bucket is not None:
            owner.approvals[bucket] += 1

    def _approval_decide_call(self, key: str, method: str, args,
                              record: dict | None = None,
                              spends: list | None = None,
                              prefer_grant: str | None = None) -> None:
        """The per-call decision (Decision 2). Off -> return immediately (byte-
        identical). class none/(a)/(b) -> proceed and count. class (c) -> consume
        a standing approval and proceed, else mint a ticket, count the prompt, and
        raise `ApprovalRequired` (the two-step's refusal).

        `record` (item 310, additive out-param) is filled in place with the
        authority the miss actually consumed, so the seam cache can bind an entry
        to THAT authority (the recorded grant, not any grant that could have
        covered): `{"scope": ("grants", [requestId, ...])}` or
        `{"scope": ("approval", requestId)}`, and `{"scope": None}` for a
        class-none/(a)/(b) call. Default `None` -> nothing recorded, so every
        existing caller is byte-identical."""
        if self.approval_policy is None or self._class_map is None:
            return
        reach = self._class_map.classify_call(key, method)
        if reach is None:
            # UNRESOLVED, not "not a boundary call". `Session.call` already
            # proved the key is provided and the method callable, so reaching
            # here means the live class map cannot answer for a call that is
            # about to fire: a stale map (a generation whose surface widened
            # without a rebuild), or a key whose provider is ambiguous across
            # realms. Either way the policy has no class for the crossing, and
            # "I could not classify it" is not "it is harmless" — proceeding was
            # the total class-(c) bypass. Refuse (fail closed); the caller
            # reloads or disambiguates.
            raise SessionError(
                f"cannot decide `{key}.{method}`: the approval policy is "
                f"enabled and the live class map resolves no crossing class for "
                f"this call, so its irreversibility is unknown. An unclassified "
                f"call is refused, never auto-approved — an unresolved "
                f"classification is not a proof of class none (item 246, "
                f"refuse-don't-degrade). This means the key resolves to no "
                f"single provider in the live generation (an ambiguous "
                f"multi-realm key), or the map is stale against the running "
                f"composition")
        klass = reach["class"]
        if klass in (None, "a", "b"):
            self._count_posture(klass)
            if record is not None:
                record["scope"] = None
            return
        # class (c): a standing approval, or a fresh ticket.
        from .approval import ApprovalRequired  # noqa: PLC0415
        try:
            ticket = self._class_map.build_ticket(
                reach, args, record_values=self.approval_record_values)
        except UnencodableTicketArgs as exc:
            raise _unencodable_args(key, method, "approval ticket",
                                    exc) from None
        self._refuse_unbounded_approval(ticket)   # issue #1755, opt-in
        # issue #1553: an operator's NO to this question refuses the re-issue it
        # was holding, once, before anything could cover it
        refusal = self._ticket_refusals.pop(ticket["hash"], None)
        if refusal is not None:
            raise ApprovalRefused(ticket, refusal)
        standing = self._find_standing_approval(ticket)
        if standing is not None:
            use = self._consume_approval(standing)   # durable spend before fire
            _note_spend(spends, standing, use, ticket)
            if record is not None:
                record["scope"] = ("approval", standing["requestId"])
                record["approvalExpiresAt"] = standing.get("expiresAt")
            return
        # item 344: a session-scoped standing grant keyed by the capability's
        # semantic identity covers ANY class-(c) call reaching it (differing
        # args included), so the shell-escape shape auto-approves against one
        # mint instead of prompting per call.
        grants = self._find_standing_grant(ticket, prefer=prefer_grant)
        if grants is not None:
            for g in grants:                   # every class-(c) cap is covered
                use = self._consume_grant(g)   # durable spend before the fire
                _note_spend(spends, g, use, ticket)
            if record is not None:
                record["scope"] = ("grants", [g["requestId"] for g in grants])
            return
        # item 251 Slice 2: a distilled `AutoApproveRule` in the bound policy that
        # covers the crossing (component glob + realm + resource scope + taint
        # subset) auto-approves it, consuming a use durably before the fire. Same
        # runtime enforcement as a hand-written rule of the identical text - the
        # distiller only selected it.
        auto = self._find_auto_approve(ticket)
        if auto is not None:
            use = self._consume_auto_rule(auto)   # durable spend before fire
            _note_spend(spends, auto, use, ticket)
            if record is not None:
                record["scope"] = ("auto", auto["requestId"])
            return
        self._issue_ticket(ticket)
        raise ApprovalRequired(ticket)

    def _refuse_unbounded_approval(self, ticket: dict) -> None:
        """Under `approvals require bounded crossings` (issue #1755, off by
        default), refuse a call whose class-(c) capability has an `unbounded`
        item-260 ceiling in the crossing component, before anything is spent or
        ticketed: no approval, single or standing, can be sized for a count the
        analysis cannot bound."""
        policy = getattr(self, "sandbox", None)
        if policy is None or not getattr(policy, "approvals_bounded", False):
            return
        from .approval_ceilings import first_unbounded  # noqa: PLC0415
        hit = first_unbounded(ticket.get("ceilings") or {})
        if hit is None:
            return
        capability, reason = hit
        raise SessionError(
            f"`{ticket.get('key')}.{ticket.get('method')}` reaches capability "
            f"`{capability}`, which needs approval, and its crossing count is "
            f"unbounded: {reason}. The policy says `approvals require bounded "
            f"crossings`, so the call is refused rather than ticketed (issue "
            f"#1755). Bound the loop that crosses it (docs/expressible-"
            f"iteration.md), or drop that policy line")

    def _enforce_activation_gate(self, ir: dict, class_map=None,
                                 components: set | None = None,
                                 spent_out: list | None = None) -> None:
        """The activation gate (Fix 1): under an enabled policy, a candidate whose
        ACTIVATION reach is class (c) turns the load/swap response itself into the
        ticket two-step before boot. class (a)/(b) activation reach follows the
        table (proceed / enqueue, both activation-safe). Raises `ApprovalRequired`
        naming the activation crossing, unless a standing approval covers it.

        `components` restricts the gate to the named components' activation
        bodies. `load`/`swap` boot a whole generation and pass None (every
        activation body is about to run). An admitted turn (item 330) is ADDITIVE
        — only its own components activate, the running ones already booted and
        were gated then — so `_wire_turn` names the turn's components and the
        base is not re-prompted for an activation it already ran.

        ALL-OR-NOTHING over the walk (item 204). The walk RESERVES whatever
        covers each body and commits the whole set only once every body is
        covered, so an attempt that raises on the k-th body spends nothing for
        the k-1 bodies before it. Consuming as it went made every un-booted
        attempt eat the answers it had already been given, and the retry re-asked
        them: a clean N-body load cost 2**N - 1 prompts where N would do
        (measured — the issue's "roughly N**2/2" was an under-estimate). It now
        costs exactly N. See `_reserve_spend` for why a reservation cannot leak
        authority."""
        cm = class_map if class_map is not None else self._class_map
        if self.approval_policy is None or cm is None:
            return
        from .approval import ApprovalRequired  # noqa: PLC0415
        plan: list = []
        try:
            for reach in cm.activation_reaches():
                if reach["class"] != "c":
                    continue
                if components is not None \
                        and reach.get("component") not in components:
                    continue
                ticket = cm.build_ticket(
                    reach, record_values=self.approval_record_values)
                standing = self._find_standing_approval(ticket)
                if standing is not None:
                    plan.append(self._reserve_spend("approval", standing))
                    continue
                grants = self._find_standing_grant(ticket)   # item 344
                if grants is not None:
                    for g in grants:        # every class-(c) cap is covered
                        plan.append(self._reserve_spend("grant", g))
                    continue
                auto = self._find_auto_approve(ticket)        # item 251 Slice 2
                if auto is not None:
                    plan.append(self._reserve_spend("auto", auto))
                    continue
                # Nothing covers this activation body, so this attempt cannot
                # boot and nothing it reserved is owed. Release the reservations
                # BEFORE the ticket is raised, so `_issue_ticket` decides the
                # answer round against the ledger the operator comes back to.
                self._release_spends(plan)
                self._issue_ticket(ticket)
                raise ApprovalRequired(ticket)
        except BaseException:
            self._release_spends(plan)   # a no-op after the release above
            raise
        # every body is covered, so this walk has cleared and the generation
        # boots: spend now — durably, and still strictly BEFORE any activation
        # crossing can fire (consume-before-fire, Decision 3). `spent_out`
        # collects the committed requestIds so a wiring turn's `admit-decided`
        # record can name the authority it spent (design 460 §2.1).
        self._commit_spends(plan, spent_out=spent_out)

    # -- item 294 Slice 2: the capability-lease gate ------------------------

    def _enforce_lease_gate(self, ir: dict) -> None:
        """Gate every `effect lease` acquisition BEFORE boot (item 294 Slice 2).

        A lease is a class-(c)-gated, ticket-mediated acquisition, NEVER a silent
        self-mint: this is the consent bypass the design closes. Two outcomes per
        un-satisfied lease:

          * UNGATED run (no approval policy loaded): refuse the lease outright.
            There is no operator to raise the ticket to, and an unenforceable
            lease is not a lease (honest sentence 2). A program cannot self-convert
            prompt-per-call into prompt-never by declaring a lease off-policy.
          * GATED run: if a live standing grant already covers the lease cone
            (the post-approval retry, or a pre-minted grant), the lease is
            satisfied and boot proceeds. Otherwise raise ONE ticket naming the
            lease's capability cone and ttl/uses; the operator mints the grant
            FROM that ticket (`mint_standing_grant(ticket_hash=…)`) and re-loads.
            The one prompt moves from the first crossing to the acquisition — the
            item-248 economics (3 prompts to 1), never to 0.

        Roadmap item 471: when a covering rule of the lease's capability names
        approvers or demands more than one, that operator mint does not exist —
        a multi-party rule is answered by votes, so `mint_standing_grant` refuses
        on both routes, and the ticket alone would close nothing (the answer
        arrives over TIME, on the decision graph, not on the operator's call).
        The acquisition then has exactly one route, taken here and nowhere else:
        when the decision for THAT ticket is satisfied, this gate mints the lease
        grant off the satisfied ledger entry itself (`_satisfied_decision_for`)
        and spends it once. Before the votes arrive — and for a decision that is
        absent, lapsed, spent or bound to another ticket — the lease is REFUSED
        exactly as it always was, so the rule is never widened, and a lease this
        session never issued a ticket for is refused too (a generation change
        clears the outstanding-ticket table: that ticket is gone, not stale).

        Inert for every composition with no lease step, so byte-identity holds."""
        leases = _collect_lease_requests(ir)
        if not leases:
            return
        if self.approval_policy is None:
            names = ", ".join(sorted({lz["capability"] for lz in leases}))
            raise SessionError(
                f"`effect lease` refused: no approval policy is loaded, so there "
                f"is no operator to consent to the lease(s) [{names}]. A lease "
                f"acquisition is class-(c)-gated and ticket-mediated — an ungated "
                f"run cannot silently mint the grant (item 294: a program may not "
                f"self-convert prompt-per-call into prompt-never). Load under "
                f"`--approval-policy` so the lease raises a ticket to approve")
        from .approval import ApprovalRequired  # noqa: PLC0415
        for lz in leases:
            cap = lz["capability"]
            # The grant is bound to the CROSSING component the ticket names,
            # which can differ from the acquiring activation body (`lz[
            # "component"]`): a lease over a key another component provides is
            # acquired by one component and consumed at another's crossing. The
            # liveness check must use the identity the mint will use, or an
            # approved lease re-raises its ticket forever in that topology
            # (issue #2693).
            ticket = self._build_lease_ticket(lz)
            if self._live_lease_grant(ticket["component"], cap) is not None:
                continue  # already minted from an approved ticket (retry / pre-mint)
            # roadmap item 471: the lease's own votes are the answer. The mint
            # is taken from the LIVE satisfied decision for THIS ticket and from
            # nothing else (see the docstring). `in self._tickets` is the other
            # half of the binding: the mint is the retry of the load this
            # session already asked about, never a replay of a decision that
            # outlived the ticket it answered (a swap replaces the table).
            decision = (self._satisfied_decision_for(ticket)
                        if ticket["hash"] in self._tickets else None)
            if decision is not None:
                self._mint_grant(ticket_hash=ticket["hash"], decision=decision)
                self._consume_approval(decision)  # consume-before-fire (Dec. 3)
                continue
            self._issue_ticket(ticket)
            raise ApprovalRequired(ticket)

    def _build_lease_ticket(self, lz: dict) -> dict:
        """A class-(c) lease ticket the operator mints the standing grant from.

        Resolves the lease capability to its live class-(c) crossing (cone-aware,
        so a narrow lease resolves against a wider declared crossing) to bind the
        grant's component and reach-closure candidate hash — the same identity a
        proactive mint binds, so the minted grant is live for the body's crossings
        under the same closure. Refuses a lease over a capability the composition
        does not cross as class-(c) (nothing to grant) or one reachable via more
        than one closure (ambiguous — mirrors the mint/F5b guard)."""
        import hashlib  # noqa: PLC0415
        import json  # noqa: PLC0415
        cap = lz["capability"]
        targets = self._class_map.crossings_for_capability(cap) \
            if self._class_map is not None else []
        if not targets:
            raise SessionError(
                f"`effect lease {cap}` names a capability that is not a live "
                f"class-(c) crossing in this composition — there is nothing to "
                f"lease (a lease grants a boundary the code actually crosses)")
        comps = sorted({t["component"] for t in targets})
        if len(comps) > 1:
            raise SessionError(
                f"`effect lease {cap}` is reachable via {len(comps)} distinct "
                f"closures (components {', '.join(comps)}) — an ambiguous lease "
                f"cone (item 294 / F5b). Narrow the lease capability so it binds "
                f"one crossing")
        component = targets[0]["component"]
        candidate_hash = targets[0]["candidateHash"]
        body = {
            "component": component,
            "candidateHash": candidate_hash,
            "capabilities": [cap],
            "classCCapabilities": [cap],
            "kind": "lease",
            "leaseTtlMs": lz["ttlMs"],
            "leaseUses": lz["uses"],
            "leaseComponent": lz["component"],
        }
        body["hash"] = hashlib.sha256(
            json.dumps(body, sort_keys=True).encode()).hexdigest()
        return body

    def _live_lease_grant(self, component: str, capability: str):
        """The live standing grant minted for the lease over `capability` bound to
        the crossing `component`, or None. Matched by the `lease` tag, the session
        (invariant 5), un-consumed/un-revoked, and cone coverage of the lease
        capability. Used both by the gate (has this lease already been minted?)
        and by the runtime acquire (which grant does the handle name?)."""
        for g in self._grants:
            if not g.get("lease"):
                continue
            if g.get("consumed") or g.get("revoked"):
                continue
            if g.get("session") != self._session_id:
                continue
            if g.get("component") != component:
                continue
            if _cap_covers(g["capability"], capability):
                return g
        return None

    def _satisfied_decision_for(self, ticket: dict) -> dict | None:
        """The PROOF that lets a multi-party `kind='lease'` crossing boot: the
        live ledger entry this session already minted from a SATISFIED decision
        for `ticket` ITSELF, or None (`roadmap item 471` round 2).

        This is the one route a quorum-gated `effect lease` has, and it is a
        narrower route than the operator mint it replaces, bound four ways:

          * the entry is the live, unconsumed, unexpired ledger entry for this
            ticket's hash, reach-closure candidate hash and component
            (`_find_standing_approval`) — a stale entry from a swapped
            generation computes a different candidate hash and fails there;
          * the decision filed under the entry's OWN round-scoped `requestId` is
            closed as `satisfied`, by `votes` or by `override` — an open question
            and a denied or expired one are not an answer;
          * that decision's own hash/candidate/component are the entry's, so no
            decision can be paired with an entry it did not mint;
          * it is SPENT once, by the caller (`_enforce_lease_gate` consumes it
            before boot), so the same decision cannot boot a second lease.

        What it does NOT do: satisfy a crossing. The grant the gate mints from
        this entry is lease-tagged and `_find_standing_grant` still refuses a
        multi-party ticket, so no class-(c) crossing is ever admitted by it —
        the lease grant is the acquisition's handle, nothing more."""
        entry = self._find_standing_approval(ticket)
        if entry is None:
            return None
        record = self._quorums.get(entry.get("requestId"))
        if record is None or record.get("outcome") != "satisfied":
            return None
        if record.get("satisfiedBy") not in ("votes", "override"):
            return None
        if (record.get("hash"), record.get("candidateHash"),
                record.get("component")) != (entry["hash"],
                                             entry["candidateHash"],
                                             entry["component"]):
            return None
        return entry

    def _decision_authorizes_grant(self, decision: dict | None,
                                   ticket_hash: str | None) -> bool:
        """Whether `decision` is the proof that lets THIS mint pass the
        `_mint_standing_grant` refusal for a multi-party rule (item 471, round
        2). True only for the lease bridge: an exact, identity-checked satisfied
        decision for THIS `kind='lease'` ticket, re-derived here rather than
        trusted.

        `decision` is never caller-supplied — the public `mint_standing_grant`
        passes none, so no operator request can take this route — and a copy, a
        stale or already-spent entry, an entry minted for another ticket, a
        non-lease ticket and a decision that is not satisfied all fail. The
        predicate `_multi_party_rules` stays load-bearing: this narrows WHO may
        ask, never WHICH rules bind."""
        if decision is None or ticket_hash is None:
            return False
        ticket = self._tickets.get(ticket_hash)
        if ticket is None or ticket.get("kind") != "lease":
            return False
        return self._satisfied_decision_for(ticket) is decision

    def _runtime_lease_acquire(self, component: str, capability: str,
                               ttl_ms, uses, key: "str | None" = None,
                               provider: object = None) -> str | None:
        """The runtime `_revl_frame.acquire_lease` bridge: resolve the standing
        grant the lease gate minted and return its `requestId` (the handle names
        it). None if no live lease grant backs it — the frame then fails closed
        (a lease never self-mints). `ttl_ms`/`uses` are informational here; the
        bounds live on the already-minted grant (its `expiresAt`/`remainingUses`).

        The grant's own component is the CROSSING component the ticket bound
        (`crossings_for_capability`), which may differ from the acquiring
        activation body's component; match on the crossing component so the handle
        names the grant the body's crossings actually consume against.

        Item 442 (issue #2693): a lease over a wiring key also registers the
        provider the key resolves to with the SESSION (keyed by request id), and
        records the ACQUIRING component as the lender together with that
        component's activation-scope hash at this moment. The handle itself
        carries no provider, so a delegatee reading fields off it gets no
        authority; and liveness of the lender is decided against the scope it
        lent from, not against the crossing scope the grant was minted for."""
        g = self._live_lease_grant(component, capability)
        if g is None:
            # the acquiring body's component is not the crossing component (the
            # lease grant was bound to the provider). Fall back to a cone match
            # ignoring component — still this session, still lease-tagged.
            for cand in self._grants:
                if cand.get("lease") and not cand.get("consumed") \
                        and not cand.get("revoked") \
                        and cand.get("session") == self._session_id \
                        and _cap_covers(cand["capability"], capability):
                    g = cand
                    break
        if g is None:
            return None
        if key is not None and provider is not None:
            # First acquirer wins, as the lender and generation do: a second
            # lease over the same crossing shares this grant (a documented
            # limit), and it must not repoint the first lender's handle at the
            # second one's provider. The lender and key are kept so a delegated
            # crossing can check the handle against what was registered.
            self._lease_providers.setdefault(g["requestId"], (
                key, provider, self._require_service(component, key),
                component))
            g.setdefault("lender", component)
            g.setdefault("lenderGeneration", self._scope_hash(component))
        return g["requestId"]

    def _require_service(self, component: str, key: str) -> str | None:
        """The service type a component's `requires` key names, from the IR."""
        for comp in (self.ir or {}).get("components") or []:
            if comp.get("name") == component:
                return (comp.get("requires") or {}).get(key)
        return None

    def _scope_hash(self, component: str) -> str | None:
        """The candidate hash of one component's ACTIVATION scope in the current
        generation, or None when no approval policy is bound (the generation
        binding is inert then, as it is for a lease)."""
        cm = self._class_map
        if cm is None:
            return None
        reach = getattr(cm, "_reach", {}).get(f"{component}:activation")
        closure = reach["closureComponents"] if reach is not None else {component}
        return cm.candidate_hash(closure)

    def lease_provider(self, request_id: str):
        """`(provider, service)` for the lease grant `request_id`, or None. The
        provider never lives on the handle; this is the only place a delegated
        crossing resolves it, and only after the grant has been looked up by id
        in this session's own ledger."""
        bound = self._lease_providers.get(request_id)
        if bound is None:
            return None
        key, provider, service, lender = bound
        return provider, service

    def delegate_begin(self, request_id: str, subject: str, key: str,
                       method: str, args: list, lender: "str | None") -> list:
        """Decide a delegated crossing and spend what it needs, returning the
        spends for the emission pairing. The provider fires AFTER this returns.

        The delegated grant is validated first (its checks do not spend), then
        the ORDINARY class-(c) decision for the provider operation runs with the
        lease grant PREFERRED: that is what spends the lease's grant for
        `key.method` and also demands coverage for every OTHER class-(c)
        capability the provider method reaches, so a provider method that reaches
        a second irreversible capability prompts for it instead of firing it
        under the lease's consent. Preferring the lease means an operator grant
        that sits earlier in the ledger is not spent in its place; a single-use
        approval the operator gave for this exact crossing still answers it, and
        is then the authority for it (the lease is not spent, but the use is
        still attributed to the delegation on the row).

        The handle must match what the lease registered (its wiring key and its
        lender), so a second lease sharing the grant cannot be used to fire the
        first lender's provider."""
        grant = self._delegation_grant(request_id, f"{key}.{method}")
        self._delegation_subject(grant, subject, lender)
        bound = self._lease_providers.get(request_id)
        if bound is None or bound[0] != key or (
                lender is not None and bound[3] != lender):
            raise SessionError(
                f"the delegated reference does not match what lease "
                f"`{request_id}` registered (wiring key `{key}`, lender "
                f"`{lender}`), so it cannot be used to cross: one grant is "
                f"lent by the party that registered it (item 442, issue #2693)")
        spends: list = []
        self._approval_decide_call(key, method, list(args or []),
                                   spends=spends, prefer_grant=request_id)
        self._loop_axes.record_call(self._loop_call_class(key, method))
        if not spends:
            # a class none/(a)/(b) operation, or no approval policy bound: the
            # lease still meters this crossing, and its spend is paired with an
            # emission record like any other.
            use = self._delegate_use(request_id, subject, f"{key}.{method}",
                                     lender=lender)
            return [{"requestId": grant["requestId"], "use": use,
                     "capability": grant["capability"],
                     "component": grant["component"]}]
        # The crossing was made THROUGH the delegated reference, so the row
        # records who lent it and who used it whichever authority answered the
        # decision. When an operator's single-use approval answered instead of
        # the lease, the lease is not spent, but the operator still reads that
        # the delegatee used the lender's handle.
        self._delegate_attribute(grant, subject, lender)
        return spends

    def delegate_fired(self, spends: list) -> None:
        """After the provider returned, pair each spend with its emission record,
        exactly as `Session.call` does for an ordinary crossing."""
        self._record_spend_emissions(spends)

    def _runtime_lease_revoke(self, request_id: str) -> dict:
        """The lease disposer's own-requestId revoke (item 294, the scoped
        exemption). Retires the grant the acquiring scope minted, by id, on the
        LIFO teardown — the always-safe direction (revoking your OWN authority
        only narrows). It bypasses the operator gate because it names only the
        grant it owns; a disposer naming any other grant never reaches here (the
        lowering refuses a lease `undo` that is not `l.revoke()`)."""
        return self.revoke_standing_grant(request_id=request_id)

    def _ticket_ttl_ms(self, ticket: dict) -> int | None:
        """The tightest ttl a bound policy imposes on this ticket's capabilities,
        or None (item 246, Slice 2). A ticket covering several capabilities is
        bounded by the shortest of their `requires approval ttl` rules."""
        if self.sandbox is None \
                or getattr(self.sandbox, "approval_rule_for", None) is None:
            return None
        ttls = []
        for cap in ticket.get("capabilities") or []:
            rule = self.sandbox.approval_rule_for(cap)
            if rule is not None and rule.ttl_ms is not None:
                ttls.append(rule.ttl_ms)
        return min(ttls) if ttls else None

    def _spendable_entry_for_ticket(self, ticket_hash: str,
                                    raiser: str) -> dict | None:
        """A ledger entry for this ticket hash that `raiser` could still spend at
        a crossing: minted for it (issue #3216), not yet consumed, not expired. Deliberately WEAKER than
        `_find_standing_approval` (which also pins the component and the live
        candidate hash before letting a token fire) — this one only asks whether
        an unanswered yes is still standing for the question, which is what the
        round bookkeeping below turns on."""
        for entry in self._ledger:
            if entry["hash"] != ticket_hash:
                continue
            if entry["consumed"]:
                continue
            if raiser not in (entry.get("proposers") or ()):
                continue
            if self._expired(entry):
                continue
            return entry
        return None

    def _issue_ticket(self, ticket: dict) -> dict:
        """Put `ticket` on the outstanding-ticket table and open the answer ROUND
        the operator's yes will be minted into. Every gate that raises an
        `ApprovalRequired` goes through here.

        A ticket hash names a QUESTION, not one asking of it: it is derived from
        the component, the reach-closure candidate hash, the ticket kind and the
        args digest, all of which are stable across repeats. So the identical
        class-(c) crossing attempted twice, and an activation gate re-run after a
        load that raised and never committed, both re-raise a hash the server has
        issued before. Those are new questions and each is owed its own yes.

        The round advances only when nothing spendable is standing for the hash.
        While a minted approval is still unconsumed, re-raising does NOT open a
        new round, so a duplicate `approve_ticket` for it stays the idempotent
        no-op it must be (item 427 F5, `approve_ticket`). Once that approval has
        been spent at its one crossing, the next raise opens the next round and
        the operator can answer again — which is the whole two-step, and what
        makes a repeated crossing approvable at all.

        A multi-party question is the same slot with one more reason not to
        advance: a quorum's votes arrive over TIME (roadmap item 471), so the
        proposer retrying the crossing, or a client re-issuing the call after a
        load, would otherwise discard the votes already cast against the question
        and move the goalposts under the approvers. While the round's quorum is
        still open to votes, the round stands, `_open_quorum` hands back the same
        record, and the deadline the votes are bound to does not restart either:
        a question's clock starts when it is ASKED, not when the first voter
        arrives, or a slow voter could extend the window indefinitely."""
        h = ticket["hash"]
        # roadmap item 471: a crossing whose covering rule demands more distinct
        # approvers than this session's one proposer leaves eligible is refused
        # HERE, at the asking, rather than issuing a ticket no vote can answer.
        # `_ticket_approval_shape` also refuses here when the crossing reaches
        # capabilities whose rules name different approver sets, because no single
        # set of humans can answer for it.
        rule = self._ticket_approval_shape(ticket)
        if rule is not None:
            shortfall = self._quorum_shortfall(rule)
            if shortfall is not None:
                raise SessionError(
                    f"cannot decide `{ticket.get('component')}`: {shortfall}")
        raiser = self._operator_token()
        self._tickets[h] = ticket
        self._ticket_proposers.setdefault(h, set()).add(raiser)
        # issue #3216: a yes standing for ANOTHER operator's asking does not
        # answer this one, so it opens a round of its own, pending until a yes
        # names this raiser
        if self._spendable_entry_for_ticket(h, raiser) is None:
            if not self._quorum_pending(h):
                self._ticket_rounds[h] = self._ticket_rounds.get(h, 0) + 1
            pending = self._ticket_pending_raisers.setdefault(h, {})
            round_ = self._ticket_rounds.get(h, 1)
            if pending.get(raiser) != round_:
                pending.pop(raiser, None)
                pending[raiser] = round_
        self._show_pending_raisers(h)
        # the quorum opens HERE, on the asking, and not on the first vote: the
        # record's `expiresAt` is the deadline every vote is bound to, and it has
        # to run from the question rather than from whoever answers it last.
        if rule is not None:
            self._open_quorum(ticket, rule)
        if self._owner is not None:
            self._owner.prompts["perCall"] += 1
        self._count_posture("c")
        return ticket

    def _show_pending_raisers(self, ticket_hash: str) -> None:
        """Issue #3216: the card names every operator whose asking of the
        ticket is still unanswered (`proposers`), so the approver sees whose
        call a yes would let through and can name one. Written after the hash:
        the question is the same whoever asks it. With no operator profile there
        is one unnamed identity and the card is unchanged."""
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            return
        names = [t for t in self._ticket_pending_raisers.get(ticket_hash, {}) if t]
        if names:
            ticket["proposers"] = names
        else:
            ticket.pop("proposers", None)

    def _ledger_entry_for_ticket(self, ticket_hash: str,
                                 proposer: str) -> dict | None:
        """The latest entry minted for `proposer`'s asking of this ticket, if
        any, consumed or not (F5: one asking mints AT MOST one approval).
        `approve_ticket`'s idempotent-resend path has to recognize an asking
        that was already answered whether or not that yes has fired yet, not
        only a still-spendable one (that is `_find_standing_approval`'s job, at
        the crossing).

        Scoped to the proposer (issue #3216) as well as to the hash: a yes is
        minted for one operator's asking, so a resend naming that operator lands
        on it, and another operator's asking of the same question is answered
        on its own. A new asking by the same operator after its yes was spent
        is pending again (`_ticket_pending_raisers`), so it is minted afresh
        rather than reported back as the spent one."""
        for entry in reversed(self._ledger):
            if entry["hash"] == ticket_hash \
                    and entry.get("proposers") == [proposer]:
                return entry
        return None

    # -- roadmap item 471: multi-party approval (N-of-M, separation of duties) --
    #
    # A policy rule may name the operators who may answer a crossing
    # (`capability C requires approval require N of {a, b, c}`), and when N > 1
    # one yes is not enough: the crossing stays refused until N distinct named
    # approvers, none of them the operator who PROPOSED it, have each cast a vote
    # bound to this exact question. The question is the one the single-approver
    # path already asks (`_ticket_approval_shape` reads the same covering rule as
    # `_ticket_ttl_ms`), and the answer is minted through the same
    # `_mint_ticket_entry`, so a quorum approval is an ordinary ledger entry: it
    # is consumed at the crossing by `_find_standing_approval` / `_consume_approval`
    # exactly as a single yes is, and every existing invariant (hash-bound,
    # candidate-bound, single-use, session-scoped, consume-before-fire) holds
    # unchanged. A standing grant and a distilled auto-approve rule are
    # DELIBERATELY not consulted for a multi-party ticket: each of those is one
    # operator's authority recorded once, and one operator's authority is not N
    # distinct humans. That exclusion is enforced in ONE place, the
    # `_multi_party_rules` predicate, and NOT by three guards a fourth admission
    # path could miss: `mint_standing_grant` refuses to mint (both routes),
    # `_find_standing_grant` refuses to match a grant minted before the rule was
    # bound, and `_auto_rule_covers` refuses to cover. See its docstring for the
    # full call-site list, including why `_find_standing_approval` is not one.
    #
    # The one path that does NOT end in a refusal is an `effect lease` under a
    # multi-party rule: its acquisition has no operator mint left (the predicate
    # refuses it), so `_enforce_lease_gate` retries it against the DECISION
    # instead — the lease grant is minted off the satisfied ledger entry for
    # that very lease ticket, once, and spent before boot. Refused before the
    # votes arrive, and never a class-(c) admission: the grant is lease-tagged,
    # so the same predicate still turns it away at every crossing.
    #
    # What is new is the decision graph `self._quorums` keeps and the `quorum-*`
    # WAL records it writes: who was asked, who voted, which votes were refused
    # and why, and how the decision closed. The graph is keyed by the round-scoped
    # `requestId` the ledger mints against, because a ticket hash names a QUESTION
    # (see `_issue_ticket`) and the next asking of that question owes its own
    # quorum rather than inheriting the last one's votes.

    def _multi_party_rules(self, ticket: dict) -> list:
        """THE item-471 predicate: every covering policy rule that DENIES
        single-party authority over this crossing, or `[]` when every covering
        rule is answerable by one operator's standing yes (`roadmap item 471`).

        A rule denies it when it names the operators who may answer at all
        (`require 1 of {a, b}` is "either of these two humans"), when it demands
        more than one distinct approver (`require 2 of {a, b, c}`), or both. A
        rule that names approvers is answered by those humans' votes; a rule that
        demands several is answered by several distinct ones. Either way it is
        NOT a question one operator's standing authority can answer.

        This is the only predicate that decides it, and every admission path
        consults THIS method rather than re-spelling the condition, so a fourth
        path cannot be added that quietly forgets it:

          * the VOTE path: `_ticket_approval_shape`, and through it
            `_issue_ticket`, `approve_ticket`, `override_ticket`,
            `escalate_ticket`, `revoke_ticket` and `quorum_state`;
          * the STANDING-GRANT path: `mint_standing_grant` refuses the mint on
            BOTH ways of naming what is granted (`ticket_hash=` and
            `capability=`), so no such grant can ever exist, and
            `_find_standing_grant` refuses to match one (`_live_grant_for`, its
            only grant primitive, is therefore never reachable for such a
            ticket either). The one request that is NOT refused is the lease
            bridge below, and it is not an operator request at all;
          * the LEASE path (item 294): an `effect lease` gated by a multi-party
            rule is not widened either — there is no caller-supplied mint left
            for its gate to admit on, so its acquisition is forced onto the vote
            path (`_enforce_lease_gate`). The single route it keeps is the answer
            the operators give: once the decision for THAT lease ticket is
            satisfied, the gate mints the lease grant itself, off that decision
            and nothing else (`_satisfied_decision_for`), and `_mint_grant`
            accepts the mint only when `_decision_authorizes_grant` re-derives
            the same proof for that very hash, for a `kind='lease'` ticket, and
            spends it once (`_consume_approval`);
          * the DISTILLED AUTO-APPROVE path: `_auto_rule_covers`, and through it
            `_find_auto_approve`.

        `_find_standing_approval` is deliberately NOT among the call sites: it is
        how an ALREADY SATISFIED quorum's ledger entry is spent at its one
        crossing, so gating it would deadlock the very vote path this predicate
        protects."""
        if self.sandbox is None \
                or getattr(self.sandbox, "approval_rule_for", None) is None:
            return []
        return [rule for rule in (
            self.sandbox.approval_rule_for(cap)
            for cap in ticket.get("capabilities") or [])
            if rule is not None and (rule.names_approvers() or rule.is_quorum())]

    def _never_standing_rules(self, ticket: dict) -> list:
        """THE issue-#1982 predicate: every `(capability, rule)` pair in which a
        capability this crossing reaches is marked never-standing by the bound
        policy, or `[]` when none is (issue #1982; `_multi_party_rules` is its
        item-471 sibling, and this sits beside it for the same reason).

        A never-standing capability is not unreachable and not unapprovable: the
        crossing still prompts per call and the single-use exact-hash
        `revl_approve(hash)` still answers it. What the policy refuses is the two
        STANDING forms one yes can take — the item-344 mint and the item-251
        distilled rule — because both record that yes ONCE and then cover every
        later crossing until `uses`/the TTL runs out, and no clause could bound
        that before. Fail-closed at both ends:

          * the MINT path: `_mint_grant` refuses on BOTH ways of naming what is
            granted (`ticket_hash=` and `capability=`), so no such grant can ever
            exist;
          * the DISTILLED path: `_auto_rule_covers` refuses to match a distilled
            rule over such a crossing, `distillation_offers` never offers one,
            and `apply_distillation` refuses to install one (item 251's rules are
            standing auto-approval reached by a different verb, which is exactly
            the way around a mint-only check);
          * the EVAL path: `_find_standing_grant` refuses a grant that already
            exists — minted before this rule was bound to the session, or carried
            across a `dataclasses.replace` — so binding the clause never leaves an
            older grant live.

        The granularity is the ticket's `capabilities` fold, exactly what
        `_multi_party_rules` reads: a capability is marked per BOUNDARY, so a
        crossing that reaches a never-standing boundary is refused the standing
        shape as a whole rather than partially widened. A lease mint is refused
        too — `effect lease` IS a standing authority for the capability it leases,
        so a policy that marks that capability never-standing refuses it, with
        the operator's `effect lease` and their policy clause the two things that
        contradict each other."""
        if self.sandbox is None \
                or getattr(self.sandbox, "never_standing_for", None) is None:
            return []
        # EVERY capability slot the ticket carries, not just the one the caller
        # spelled: `capabilities` is the worst-class-over-reach fold and
        # `classCCapabilities` the bound class-(c) spellings, and a ticket that
        # names the capability in only one of them must still be refused - a
        # capability context this predicate cannot see is not a capability
        # context it may read as allowed (fail-closed).
        seen: set[str] = set()
        pairs = []
        for cap in (list(ticket.get("capabilities") or ())
                    + list(ticket.get("classCCapabilities") or ())):
            if cap in seen:
                continue
            seen.add(cap)
            rule = self.sandbox.never_standing_for(cap)
            if rule is not None:
                pairs.append((cap, rule))
        return pairs

    def _ticket_approval_shape(self, ticket: dict):
        """The bound policy's multi-party shape for this ticket, or None when the
        covering rules are all single-approver (`roadmap item 471`).

        A ticket covers every capability its crossing reaches, and each may carry
        its own rule. Two capabilities demanding DIFFERENT approver sets cannot
        both be honoured by one answer, so that crossing is refused here rather
        than silently answered against one of the two rules: "which humans does
        this need" must have one answer or none (item 246's refuse-don't-degrade,
        applied to the multi-party clause)."""
        shapes = self._multi_party_rules(ticket)
        if not shapes:
            return None
        distinct = {(rule.require, rule.approvers) for rule in shapes}
        if len(distinct) > 1:
            named = "; ".join(
                f"`{cap}` needs {rule.quorum_text()}"
                for cap, rule in ((c, self.sandbox.approval_rule_for(c))
                                  for c in ticket.get("capabilities") or ())
                if rule in shapes)
            raise SessionError(
                f"cannot decide `{ticket.get('component')}`: this crossing "
                f"reaches capabilities whose approval rules name different "
                f"approver sets ({named}), so no single set of humans can answer "
                f"for it. Write one `require N of {{…}}` clause covering every "
                f"capability the crossing reaches, or none (roadmap item 471, "
                f"fail closed on an ambiguous quorum)")
        return shapes[0]

    def _quorum_request_id(self, ticket_hash: str) -> str:
        """The round-scoped id a multi-party decision is filed under: the same id
        `_mint_ticket_entry` mints against, so the votes of one asking of a
        question can never satisfy the next asking of it (see `_issue_ticket`)."""
        round_ = self._ticket_rounds.get(ticket_hash, 1)
        return ticket_hash if round_ <= 1 else f"{ticket_hash}#r{round_}"

    def _quorum_pending(self, ticket_hash: str) -> bool:
        """Whether a multi-party question for this hash is still open to votes in
        the round it was asked in. `_issue_ticket` consults this before opening a
        new round so that re-raising an unanswered quorum keeps its votes (and
        its deadline) instead of restarting the asking under the approvers."""
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        return (record is not None and record["outcome"] is None
                and record["expiredAt"] is None)

    def _record_quorum(self, kind: str, entry: dict) -> None:
        """Write one record of the decision graph, durably and in memory. The WAL
        is the cross-session audit surface (`quorum-*` records are consent facts,
        so they consume no seq); `_approval_records` is the in-memory mirror the
        session can be read back from."""
        wal = self._approval_wal()
        if wal is not None:
            wal.record_quorum_event(kind, entry)
        self._approval_records.append({"record": kind, **entry})

    def _quorum_binding(self, record: dict) -> dict:
        """The identity a vote or a decision is bound to: the ticket hash (which
        carries the arguments digest), the reach-closure candidate hash, the
        component and the round-scoped request id. Every vote row, refusal and
        terminal record carries it, so the graph is joinable to the `approval-
        granted` entry it authorizes and to the `approval-consumed` spend that
        followed."""
        return {"requestId": record["requestId"], "hash": record["hash"],
                "candidateHash": record["candidateHash"],
                "component": record["component"], "kind": record.get("kind"),
                "round": record["round"]}

    def _quorum_shortfall(self, rule) -> str | None:
        """Why no vote can ever satisfy `rule` in this session, or None.

        The interesting case is separation of duties biting: the operator
        proposing the crossing is one of the named approvers, and the rule wants
        more approvers than remain once the proposer is excluded. `require 2 of
        {alice, bob}` proposed by alice names one eligible approver and demands
        two, so the honest outcome is a refusal at the crossing rather than a
        ticket that can never be answered. The proposer is the session's bound
        operator token (there is exactly one identity per session, see the header
        of this block)."""
        proposer = self._operator_token()
        eligible = [name for name in rule.approvers if name != proposer]
        if len(eligible) >= rule.require:
            return None
        return (f"its approval rule demands {rule.quorum_text()}, but the operator "
                f"proposing this crossing is `{proposer or 'nobody'}`, so only "
                f"{len(eligible)} distinct approver"
                f"{'' if len(eligible) == 1 else 's'} other than the proposer can "
                f"vote and the count can never be reached. Name approvers who can "
                f"answer without the proposer counting for two (roadmap item 471, "
                f"separation of duties)")

    def _open_quorum(self, ticket: dict, rule) -> dict:
        """Enter `ticket` into voting for its current round, opening the decision
        graph if this round has none yet, and return the record.

        Opening is idempotent WITHIN a round: the same question re-raised after a
        load that raised and never committed must not throw away the votes already
        cast against it. Across rounds the record is fresh, which is the point:
        the approvals already spent cannot answer the next asking.

        A shape this session cannot satisfy is refused HERE, before any vote is
        counted, with a message naming the rule and the proposer (see
        `_quorum_shortfall`; `_issue_ticket` refuses the crossing earlier still)."""
        request_id = self._quorum_request_id(ticket["hash"])
        record = self._quorums.get(request_id)
        if record is not None:
            return record
        shortfall = self._quorum_shortfall(rule)
        if shortfall is not None:
            raise SessionError(
                f"cannot decide `{ticket.get('component')}`: {shortfall}")
        proposer = self._operator_token()
        now = self._now_ms()
        ttl_ms = self._ticket_ttl_ms(ticket)
        record = {
            "requestId": request_id,
            "hash": ticket["hash"],
            "candidateHash": ticket["candidateHash"],
            "component": ticket["component"],
            "kind": ticket.get("kind"),
            "round": self._ticket_rounds.get(ticket["hash"], 1),
            "capabilities": list(ticket.get("capabilities") or ()),
            "require": rule.require,
            "approvers": list(rule.approvers),
            "rule": rule.quorum_text(),
            "proposer": proposer,
            "openedAt": now,
            # the deadline the votes are bound to: the tightest `requires approval
            # ttl` over the covered capabilities, exactly the token's own ttl, so a
            # vote cannot outlive the approval it would authorize.
            "expiresAt": (now + ttl_ms) if ttl_ms is not None else None,
            "expiredAt": None,
            "votes": {},           # operator token -> its one vote row
            # issue #979: derived principal -> the name it voted under. The
            # DISTINCTNESS unit: `votes` keys on the name a cast counted for,
            # which two casts from one principal can differ in, so the count of
            # `votes` alone cannot tell N principals from one operator asserting
            # N names. In-memory only (the durable form is the `principal` field
            # on each `quorum-vote` row), because it is a projection of the rows
            # and a second durable copy could disagree with them.
            "principals": {},
            "outcome": None,       # None while open; else satisfied/denied/…
            "satisfiedBy": None,   # "votes" | "override", once decided
            "resolvedAt": None,
        }
        self._quorums[request_id] = record
        self._record_quorum("quorum-open", {
            **self._quorum_binding(record),
            "capabilities": record["capabilities"], "require": record["require"],
            "approvers": record["approvers"], "rule": record["rule"],
            "proposer": proposer, "openedAt": now,
            "expiresAt": record["expiresAt"]})
        return record

    def _lapse_quorum(self, record: dict) -> bool:
        """Whether the question's deadline has passed, latching the timeout the
        first time it has (the same dead latch `_expired` applies to a grant, so a
        clock that moves backwards cannot revive an answerable question).

        A question that was already ANSWERED or WITHDRAWN must be ruled out by the
        caller BEFORE this runs. The deadline bounds the VOTES, not the answer:
        overwriting a `satisfied` record with `expired` retracts an authority after
        the fact - the entry it minted stays live and spendable while the graph
        says its decision is gone - and desynchronises the admission receipt
        minted at that spend from the decision graph the receipt claims to
        summarize. The three call sites therefore ask `_closed_reason` first and
        let an already-decided question refuse on its own terms; only an `expired`
        record (whose outcome this cannot change) falls through to the lapse, so
        the pinned `lapsed` message is preserved. No refusal is widened: every
        outcome that was refused before is still refused, only the rewrite and the
        reason change.

        The deadline still REFUSES a decided question that reaches here - one
        outcome, `escalated`, does, because `override_ticket` carves escalation
        out of its closed check: after escalation the override is the only path
        left, so the carve-out has to reach this call. What it must not do is
        re-answer: the timeout is not a second, contradictory decision, so a
        record that already names an outcome returns True (refused) without
        writing `expired` over the outcome an operator actually chose. The two
        early returns above are untouched, so the `expired` path is
        byte-identical and its `quorum-expired` row is written exactly once."""
        if record["outcome"] == "expired":
            return True
        if record["expiredAt"] is not None:
            return True
        if self._expired(record):
            if record["outcome"] is not None:
                return True
            record["outcome"] = "expired"
            record["resolvedAt"] = record["expiredAt"]
            self._record_quorum("quorum-expired", {
                **self._quorum_binding(record), "proposer": record["proposer"],
                "require": record["require"], "approvers": record["approvers"],
                "counted": self._counted(record), "expiresAt": record["expiresAt"],
                "expiredAt": record["expiredAt"]})
            return True
        return False

    @staticmethod
    def _counted(record: dict) -> int:
        """How many distinct approvers have voted YES and been counted. One row
        per operator token, so a repeat vote cannot inflate it."""
        return sum(1 for row in record["votes"].values()
                   if row["vote"] == "approve")

    def _closed_reason(self, record: dict) -> str | None:
        """Why this question can no longer be voted on, or None while it is open.
        A satisfied or denied quorum is closed (the decision was made); an
        escalated or revoked one is closed by the operator who closed it; an
        expired one ran out of time."""
        outcome = record["outcome"]
        if outcome is None:
            return None
        return {"satisfied": "closed-decision", "denied": "closed-decision"}.get(
            outcome, outcome)

    def _refusal_row(self, record: dict, action: str, reason: str,
                     voter: str) -> dict:
        """One `quorum-refused` row: the binding, the act, the reason and WHO was
        turned away. `at` is the refusal's own clock reading, so the graph can be
        read in time order. `at` does NOT scope a receipt's refusal set
        (`quorum._refusal_rows`): the session clock is ratcheted to a high-water
        floor, so two acts a microsecond apart can carry the same millisecond, and
        a refusal that happened strictly after the spend would then read as if it
        preceded it. The receipt bounds its refusals by the POSITION of the row
        that minted the authority, which has no ties."""
        return {**self._quorum_binding(record), "action": action,
                "reason": reason, "voter": voter,
                "counted": self._counted(record),
                "require": record["require"], "proposer": record["proposer"],
                "at": self._now_ms()}

    def _cast_binding(self, record: dict, action: str, *, as_token: str | None,
                      vote: str | None) -> dict:
        """What a SIGNED cast signs: the question's binding plus the act being
        taken on it (issue #979, `revl.mcp.quorum.cast_message`).

        It is `_quorum_binding` widened by three fields the question itself does
        not carry, because a signature over the question alone would be a
        signature over "something about this question" rather than over this act:
        the ACTION separates a vote from an escalation, a revocation and an
        override (which are three different authorities); the VOTE separates an
        approval from a denial; and the asserted TOKEN pins which row the graph
        is being asked to write, so a proof is not transferable to a second name
        that happens to share the key."""
        return {**self._quorum_binding(record), "action": action,
                "vote": vote, "asToken": as_token}

    def _bind_cast(self, record: dict, action: str, *, as_token: str | None,
                   as_secret: str | None, as_proof: str | None = None,
                   vote: str | None = None):
        """Resolve WHO is acting on this question, or refuse (issue #979).

        The one place a multi-party act's identity is decided, for every act that
        takes an `as_token`: the vote, the escalation, the revocation and the
        override. Before this, each of them attributed the act to the string the
        caller supplied, so the identity a record named was the identity the
        caller typed — and a count of those is a count of one operator's
        assertions, not of principals.

        Two credential kinds reach it. A BEARER secret (`as_secret`), which the
        caller hands over and the session hashes; and a SIGNATURE (`as_proof`)
        over this question's own binding, which the session checks against the
        public key the profile declares and which never puts the operator's key
        material on the wire at all. The second is the one a deployment should
        use: a secret that crossed the wire once is replayable against every
        later question by anything that saw it, and the session itself is one of
        the things that saw it.

        Delegates the decision itself to :func:`revl.mcp.quorum.resolve_cast`,
        which is pure over (asserted name, presented credential, the question
        binding, the clock, the session's bound operator, the served registry)
        and returns either a bound
        :class:`~revl.mcp.quorum.Cast` or an
        :class:`~revl.mcp.quorum.UnboundCast`. An unbound identity is written to
        the decision graph as a `quorum-refused` row and then raised: the refusal
        is recorded before it is raised, like every other refusal here, so a
        caller probing the protocol with names it cannot prove leaves a trace.

        The row carries `proven: False` and the name that was ASSERTED, never the
        credential presented against it: the graph is durable and read by
        auditors, and a refusal row that echoed a secret would turn the audit
        trail into a credential store."""
        outcome = _quorum.resolve_cast(
            as_token=as_token, as_secret=as_secret, as_proof=as_proof,
            binding=self._cast_binding(record, action, as_token=as_token,
                                       vote=vote),
            now_ms=self._now_ms(),
            bound=getattr(self, "operator", None),
            registry=getattr(self, "operator_registry", None),
            # issue #1463: "transport" when the HTTP transport authenticated the
            # bound operator for this request; the label is the only difference
            bound_by=getattr(self, "operator_bound_by", "session"))
        if isinstance(outcome, _quorum.UnboundCast):
            self._record_quorum("quorum-refused", {
                **self._refusal_row(record, action, outcome.reason,
                                    outcome.asserted),
                "proven": False})
            raise SessionError(outcome.message)
        return outcome

    def _refuse_vote(self, record: dict, reason: str, message: str, voter: str) -> None:
        """Record a vote that was NOT counted and refuse it. Every refusal is
        written down before it is raised: a quorum whose failures are invisible is
        a quorum an attacker can probe without a trace."""
        self._record_quorum("quorum-refused",
                            self._refusal_row(record, "vote", reason, voter))
        raise SessionError(message)

    def _cast_vote(self, ticket: dict, rule, *, vote: str, as_token: str | None,
                   as_secret: str | None = None,
                   as_proof: str | None = None) -> dict:
        """Cast one approver's vote against an outstanding multi-party ticket and
        report the decision graph.

        The refusals are the point of the mechanism, and each is recorded before
        it is raised:

        * a vote from outside the rule's named set is refused (fail closed: an
          approver the policy did not name cannot be counted, and neither can an
          unidentifiable one);
        * the PROPOSER's own vote is refused, so a quorum can never be closed by
          the operator who asked for the crossing (separation of duties);
        * an identity that cannot be BOUND is refused before anything else is
          looked at (issue #979). A cast counts for the session's own serve-time
          operator, or for an operator whose declared vote credential the caller
          proved, and for nothing else; a bare `as_token` naming somebody else is
          a string the caller typed and is refused, not believed. See
          `_bind_cast` and `revl.mcp.quorum.resolve_cast` for what that binding
          does and does not prove;
        * a second vote asserted under a name that already voted is refused, so
          one NAME supplies one vote toward the N;
        * a second vote from a PRINCIPAL that already voted is refused under
          another name too. The principal is derived (the session binding, or
          the credential digest that was proven), so two profile entries sharing
          one secret are one principal and supply one vote between them — a
          count of names cannot see that, and a quorum's whole content is that
          the N are distinct;
        * a vote against a question that is already decided, escalated, revoked,
          or past its deadline is refused;
        * a vote whose question no longer matches the live candidate is refused,
          so a swap that changed the reach closure invalidates the pending votes
          exactly as it invalidates a standing token;
        * a vote that is neither `approve` nor `deny` is refused rather than
          coerced.

        Only after all of that does the vote count, and a counted vote either
        closes the decision (minting the approval through the ordinary ledger) or
        leaves the question open with one more name against it."""
        self._refuse_if_halted("revl_approve")   # issue #2991
        record = self._open_quorum(ticket, rule)
        cast = self._bind_cast(record, "vote", as_token=as_token,
                               as_secret=as_secret, as_proof=as_proof,
                               vote=vote)
        voter = cast.voter
        if vote not in ("approve", "deny"):
            self._refuse_vote(
                record, "malformed-vote",
                f"unparseable vote {vote!r} on ticket {ticket['hash']}: a vote is "
                f"`approve` or `deny` (roadmap item 471, fail closed on an "
                f"unparseable vote)", voter)
        closed = self._closed_reason(record)
        if closed is not None and closed != "expired":
            self._refuse_vote(
                record, closed,
                f"ticket {ticket['hash']} is already {record['outcome']}: its "
                f"decision is made and a late vote is not counted (roadmap item "
                f"471)", voter)
        if self._lapse_quorum(record):
            self._refuse_vote(
                record, "expired",
                f"ticket {ticket['hash']} lapsed at {record['expiresAt']}: its "
                f"approval ttl ran out before the quorum answered, so no vote can "
                f"be counted against it. Re-issue the call for a fresh ticket "
                f"(roadmap item 471)", voter)
        if record["candidateHash"] != ticket["candidateHash"] \
                or record["component"] != ticket["component"]:
            self._refuse_vote(
                record, "stale-candidate",
                f"ticket {ticket['hash']} no longer matches the live candidate "
                f"({record['component']}@{record['candidateHash']} against "
                f"{ticket['component']}@{ticket['candidateHash']}): the reach "
                f"closure changed under the question, so its votes are void",
                voter)
        if record["approvers"] and voter not in record["approvers"]:
            self._refuse_vote(
                record, "unknown-approver",
                f"`{voter or 'nobody'}` is not one of the approvers this crossing "
                f"names ({', '.join(record['approvers'])}): an unnamed identity "
                f"cannot be counted toward {record['rule']} (roadmap item 471, "
                f"fail closed)", voter)
        if voter == record["proposer"]:
            self._refuse_vote(
                record, "proposer",
                f"`{voter}` proposed this crossing and cannot also approve it: "
                f"{record['rule']} needs {record['require']} distinct approvers "
                f"other than the proposer (roadmap item 471, separation of "
                f"duties)", voter)
        if voter in record["votes"]:
            self._refuse_vote(
                record, "duplicate-voter",
                f"`{voter}` already voted on ticket {ticket['hash']} "
                f"({record['votes'][voter]['vote']}): one operator supplies one "
                f"vote toward {record['rule']}, and a repeat is not counted "
                f"(roadmap item 471)", voter)
        prior = record["principals"].get(cast.principal)
        if prior is not None and prior != voter:
            self._refuse_vote(
                record, "same-principal",
                f"`{voter}` and `{prior}` are the SAME principal on this session "
                f"(both cast under {cast.how}), so they supply one vote between "
                f"them, not two: {record['rule']} counts {record['require']} "
                f"distinct principals and a count of distinct NAMES is not that "
                f"(roadmap item 471, issue #979)", voter)

        now = self._now_ms()
        row = {"voteId": f"{record['requestId']}#v{len(record['votes']) + 1}",
               "voter": voter, "vote": vote, "at": now, "round": record["round"]}
        record["votes"][voter] = row
        record["principals"][cast.principal] = voter
        self._record_quorum("quorum-vote", {
            **self._quorum_binding(record), "voteId": row["voteId"],
            "voter": voter, "vote": vote, "at": now,
            # issue #979: WHAT bound this cast's identity, and the derived
            # principal it counts as. The principal is a hash of the credential
            # digest, never the digest, so the durable graph names the
            # distinctness unit without carrying the verifier that would let a
            # reader of the record forge the next cast.
            "principal": cast.principal, "boundBy": cast.how,
            "counted": self._counted(record), "require": record["require"],
            "proposer": record["proposer"]})
        result = {
            "approved": False, "hash": ticket["hash"],
            "candidateHash": ticket["candidateHash"],
            "component": ticket["component"], "kind": ticket.get("kind"),
            "requestId": record["requestId"], "vote": vote, "voter": voter,
            "voteId": row["voteId"], "counted": self._counted(record),
            "require": record["require"],
            "approvers": list(record["approvers"]),
            "outstanding": [name for name in record["approvers"]
                            if name not in record["votes"]],
            "outcome": record["outcome"], "satisfiedBy": record["satisfiedBy"],
        }
        if vote == "approve" and self._counted(record) >= record["require"]:
            return self._decide_satisfied(record, ticket, result)
        # a vote that did not satisfy the count can still have made the count
        # UNREACHABLE - enough named approvers have said no that the rest cannot
        # carry it. Close the question rather than let it hang as an unanswerable
        # ticket. (`_decide_denied` is a no-op while the count is still
        # reachable, and it is called exactly once per vote.)
        self._decide_denied(record)
        result["outcome"] = record["outcome"]
        return result

    def _decide_denied(self, record: dict) -> bool:
        """Close the question as DENIED when the remaining approvers can no longer
        reach the count, and report whether it closed.

        The question becomes arithmetically dead in one of two ways. A named
        approver said no and the rest cannot carry the count: that is a DENIAL,
        and the record names who denied so the decision is attributable to a
        human. Or the eligible set shrank without a denial (the proposer moved
        under a question that was already asked, the defensive case): that is
        UNREACHABLE, and reading it as a refusal would blame an approver for the
        policy's arithmetic. The record says which, so an audit can tell the two
        apart; the outcome is `denied` either way, because either way the answer
        is no and the crossing stays refused."""
        remaining = [name for name in record["approvers"]
                     if name not in record["votes"]]
        separated = [name for name in remaining if name != record["proposer"]]
        counted = self._counted(record)
        if counted + len(separated) >= record["require"]:
            return False
        denied = sorted(name for name, row in record["votes"].items()
                        if row["vote"] == "deny")
        reason = "denied" if denied else "unreachable"
        record["outcome"] = "denied"
        record["resolvedAt"] = self._now_ms()
        self._record_quorum("quorum-denied", {
            **self._quorum_binding(record), "reason": reason,
            "counted": counted, "require": record["require"],
            "approvers": record["approvers"], "proposer": record["proposer"],
            "denied": denied, "resolvedAt": record["resolvedAt"]})
        return True

    def _decide_satisfied(self, record: dict, ticket: dict, result: dict,
                          *, satisfied_by: str = "votes") -> dict:
        """Close the question as SATISFIED and mint the approval it authorizes.

        `satisfied_by` is `votes` when N distinct named approvers other than the
        proposer each cast a yes, and `override` when an emergency override closed
        it instead. The record carries both the count reached and the count
        DEMANDED plus which of the two closed it, so an override can never be read
        as a quorum of votes: it is a different authority, recorded as itself."""
        actor = record.get("decidedBy") or (
            max(record["votes"].values(), key=lambda row: row["at"])["voter"]
            if record["votes"] else self._operator_token())
        record["outcome"] = "satisfied"
        record["satisfiedBy"] = satisfied_by
        record["resolvedAt"] = self._now_ms()
        counted = self._counted(record)
        self._record_quorum("quorum-satisfied", {
            **self._quorum_binding(record), "satisfiedBy": satisfied_by,
            "counted": counted, "require": record["require"],
            "approvers": record["approvers"], "proposer": record["proposer"],
            "voted": sorted(row["voter"] for row in record["votes"].values()
                            if row["vote"] == "approve"),
            "actors": [actor], "resolvedAt": record["resolvedAt"],
            "expiresAt": record["expiresAt"],
            **({"override": record["override"]} if record.get("override")
               else {})})
        self._mint_ticket_entry(
            ticket, proposer=record["proposer"], operator=actor,
            quorum={"requestId": record["requestId"],
                    "require": record["require"], "counted": counted,
                    "approvers": list(record["approvers"]),
                    "proposer": record["proposer"],
                    "satisfiedBy": satisfied_by,
                    "voted": sorted(row["voter"] for row in record["votes"].values()
                                    if row["vote"] == "approve"),
                    **({"override": record["override"]}
                       if record.get("override") else {})})
        result.update({"approved": True, "outcome": "satisfied",
                       "satisfiedBy": satisfied_by, "counted": counted,
                       "require": record["require"]})
        return result

    def override_ticket(self, ticket_hash: str, *, reason: str | None = None,
                        as_token: str | None = None,
                        as_secret: str | None = None,
                        as_proof: str | None = None) -> dict:
        """Close a multi-party question by EMERGENCY OVERRIDE (roadmap item 471).

        The override exists for the case the item names: the named approvers
        cannot be convened, and a crossing that matters must still be decidable.
        It is a different authority from a vote and is recorded as one: the
        decision names `satisfiedBy: "override"`, carries the exempted minimum,
        the count actually reached, the operator who exercised it, whether that
        operator was also the proposer, and the reason it was given. It is never
        counted as a quorum, and a quorum that could still be reached is not
        overridable.

        A reason is required and a missing one is refused: an override without a
        stated reason is an unattributable act. Slice 2 gave this its transport:
        `revl_override` reaches it, gated by its OWN `override` operator verb and
        never by `approve` (`revl.mcp.quorum.override`). The separate verb is the
        authority statement - an operator trusted to cast one of N votes is not
        thereby trusted to stand in for all of them - and it is what a profile
        addresses when it grants or withholds the emergency path."""
        self._refuse_if_halted("revl_override")   # issue #2991
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            raise SessionError(
                f"unknown ticket hash {ticket_hash!r} - the server never issued it "
                f"(or the generation changed and the outstanding-ticket table was "
                f"replaced). Re-issue the call to get a fresh ticket (roadmap item "
                f"471, the outstanding-ticket table)")
        rule = self._ticket_approval_shape(ticket)
        if rule is None or not rule.is_quorum():
            raise SessionError(
                f"ticket {ticket_hash} does not demand a quorum, so there is "
                f"nothing to override: approving it is the ordinary path, and an "
                f"override with no quorum to bypass would be an unaudited bypass "
                f"of an ordinary refusal (roadmap item 471)")
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        if record is None:
            # the overriding operator may never have seen the ticket, so open the
            # graph here rather than refusing: the record is what makes the
            # override auditable.
            record = self._open_quorum(ticket, rule)
        actor = self._bind_cast(record, "override", as_token=as_token,
                                as_secret=as_secret, as_proof=as_proof).voter
        if not reason or not str(reason).strip():
            self._record_quorum(
                "quorum-refused",
                self._refusal_row(record, "override", "no-reason", actor))
            raise SessionError(
                f"an override of ticket {ticket_hash} must state a reason: an "
                f"emergency override is an act someone is accountable for, and "
                f"the record has to say why (roadmap item 471)")
        closed = self._closed_reason(record)
        if closed is not None and closed != "expired" \
                and record["outcome"] != "escalated":
            raise SessionError(
                f"ticket {ticket_hash} is already {record['outcome']}, so it "
                f"cannot be overridden (roadmap item 471)")
        if self._lapse_quorum(record):
            raise SessionError(
                f"ticket {ticket_hash} lapsed at {record['expiresAt']} and cannot "
                f"be overridden: re-issue the call for a fresh ticket (roadmap "
                f"item 471)")
        now = self._now_ms()
        record["override"] = {"by": actor, "reason": str(reason).strip(),
                              "at": now,
                              "selfOverride": actor == record["proposer"],
                              "proposer": record["proposer"]}
        record["decidedBy"] = actor
        result = {
            "approved": False, "hash": ticket["hash"],
            "candidateHash": ticket["candidateHash"],
            "component": ticket["component"], "kind": ticket.get("kind"),
            "requestId": record["requestId"], "vote": "override", "voter": actor,
            "counted": self._counted(record), "require": record["require"],
            "approvers": list(record["approvers"]),
            "outstanding": [name for name in record["approvers"]
                            if name not in record["votes"]],
        }
        record["outcome"] = None        # an override closes it, deliberately
        self._record_quorum("quorum-override", {
            **self._quorum_binding(record), **record["override"],
            "counted": self._counted(record), "require": record["require"],
            "approvers": record["approvers"]})
        return self._decide_satisfied(record, ticket, result,
                                      satisfied_by="override")

    def escalate_ticket(self, ticket_hash: str, *, reason: str | None = None,
                        as_token: str | None = None,
                        as_secret: str | None = None,
                        as_proof: str | None = None) -> dict:
        """Hand a multi-party question up and close its vote path (roadmap item
        471).

        Escalation is what an approver does when the rule cannot be answered as
        written: the named approvers cannot be convened, the question has stalled,
        or the change needs an authority the rule does not name. Closing the votes
        makes the remaining path the override, which is the stricter one (it is
        separately granted and separately recorded), so escalation only ever
        narrows authority: an escalated question cannot be approved by votes.

        The escalator must be an approver the rule names or the proposer, so a
        bystander cannot close somebody else's question. The record names who
        escalated it and why."""
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            raise SessionError(
                f"unknown ticket hash {ticket_hash!r} - the server never issued it "
                f"(roadmap item 471, the outstanding-ticket table)")
        rule = self._ticket_approval_shape(ticket)
        if rule is None or not rule.is_quorum():
            raise SessionError(
                f"ticket {ticket_hash} does not demand a quorum, so there is "
                f"nothing to escalate: a single-approver crossing has no stalled "
                f"vote to hand up (roadmap item 471)")
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        if record is None:
            record = self._open_quorum(ticket, rule)
        actor = self._bind_cast(record, "escalate", as_token=as_token,
                                as_secret=as_secret, as_proof=as_proof).voter
        if record["approvers"] and actor != record["proposer"] \
                and actor not in record["approvers"]:
            self._record_quorum(
                "quorum-refused",
                self._refusal_row(record, "escalate", "unknown-approver", actor))
            raise SessionError(
                f"`{actor or 'nobody'}` cannot escalate ticket {ticket_hash}: only "
                f"an approver this crossing names ({', '.join(record['approvers'])}) "
                f"or the proposer may hand it up (roadmap item 471, fail closed)")
        closed = self._closed_reason(record)
        if closed is not None and closed != "expired":
            raise SessionError(
                f"ticket {ticket_hash} is already {record['outcome']}, so it cannot "
                f"be escalated (roadmap item 471)")
        if self._lapse_quorum(record):
            raise SessionError(
                f"ticket {ticket_hash} lapsed at {record['expiresAt']}, so there is "
                f"nothing left to escalate (roadmap item 471)")
        now = self._now_ms()
        record["outcome"] = "escalated"
        record["resolvedAt"] = now
        self._record_quorum("quorum-escalated", {
            **self._quorum_binding(record), "by": actor,
            "reason": (str(reason).strip() if reason else ""),
            "counted": self._counted(record), "require": record["require"],
            "approvers": record["approvers"], "proposer": record["proposer"],
            "at": now})
        return {"escalated": True, "hash": ticket["hash"],
                "candidateHash": ticket["candidateHash"],
                "component": ticket["component"], "requestId": record["requestId"],
                "by": actor, "counted": self._counted(record),
                "require": record["require"], "outcome": "escalated",
                "how_to_resolve": ("the vote path is closed and the crossing "
                                   "stays refused: the only path that can still "
                                   "admit it is `revl_override`, which is gated by "
                                   "the `override` operator verb and records the "
                                   "admission as an override, never as a quorum "
                                   "of votes (roadmap item 471)")}

    def revoke_ticket(self, ticket_hash: str, *, reason: str | None = None,
                      as_token: str | None = None,
                      as_secret: str | None = None,
                      as_proof: str | None = None) -> dict:
        """Withdraw a multi-party request, or veto an open one (roadmap item 471).

        The proposer withdraws the crossing it asked for; an approver the rule
        names can also close the question, which is a veto. Either way the votes
        cast so far stop counting and no approval is minted, and the record names
        who closed it and why. A bystander cannot: the same fail-closed membership
        check escalation uses.

        A ticket no rule names approvers for is answered by one operator, so its
        revoke is that operator's NO (issue #1553, `_refuse_single_party_ticket`):
        the re-issue the ticket holds is refused once and fires nothing."""
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            raise SessionError(
                f"unknown ticket hash {ticket_hash!r} - the server never issued it "
                f"(roadmap item 471, the outstanding-ticket table)")
        rule = self._ticket_approval_shape(ticket)
        if rule is None:
            if as_token is not None or as_secret is not None \
                    or as_proof is not None:
                raise SessionError(
                    f"ticket {ticket_hash} names no approver set, so it is "
                    f"answered by the calling operator, not cast as anyone: "
                    f"revoke it plainly (issue #1553)")
            return self._refuse_single_party_ticket(ticket, reason)
        if not rule.is_quorum():
            raise SessionError(
                f"ticket {ticket_hash} does not demand a quorum, so it cannot be "
                f"revoked as one: revoke the standing grant instead (roadmap item "
                f"471)")
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        if record is None:
            record = self._open_quorum(ticket, rule)
        actor = self._bind_cast(record, "revoke", as_token=as_token,
                                as_secret=as_secret, as_proof=as_proof).voter
        if record["approvers"] and actor != record["proposer"] \
                and actor not in record["approvers"]:
            self._record_quorum(
                "quorum-refused",
                self._refusal_row(record, "revoke", "unknown-approver", actor))
            raise SessionError(
                f"`{actor or 'nobody'}` cannot revoke ticket {ticket_hash}: only "
                f"the proposer or an approver this crossing names "
                f"({', '.join(record['approvers'])}) may close it (roadmap item "
                f"471, fail closed)")
        closed = self._closed_reason(record)
        if closed is not None:
            raise SessionError(
                f"ticket {ticket_hash} is already {record['outcome']}, so it cannot "
                f"be revoked (roadmap item 471)")
        now = self._now_ms()
        withdrawn = sorted(name for name, row in record["votes"].items()
                           if row["voter"] == actor)
        record["outcome"] = "revoked"
        record["resolvedAt"] = now
        self._record_quorum("quorum-revoked", {
            **self._quorum_binding(record), "by": actor,
            "reason": (str(reason).strip() if reason else ""),
            "proposer": record["proposer"], "counted": self._counted(record),
            "require": record["require"], "withdrewVotes": withdrawn, "at": now})
        return {"revoked": True, "hash": ticket["hash"],
                "candidateHash": ticket["candidateHash"],
                "component": ticket["component"], "requestId": record["requestId"],
                "by": actor, "withdrewVotes": withdrawn, "outcome": "revoked"}

    def _refuse_single_party_ticket(self, ticket: dict,
                                    reason: str | None) -> dict:
        """Answer a pending single-party ticket NO (issue #1553).

        A ticket no rule names approvers for is answered by one operator: yes
        through `approve_ticket`, and now no through the same `revl_revoke` verb
        that closes a multi-party question. The no is held until the re-issue it
        answers (`_approval_decide_call`), which is refused and fires nothing.
        A yes already minted for this round and not yet spent is withdrawn with
        it (`approval-revoked`, as a standing grant's early revoke is). The
        revoke closes the round: `approve_ticket` refuses it from then on, and
        the next asking of the crossing opens a new one."""
        ticket_hash = ticket["hash"]
        by = getattr(getattr(self, "operator", None), "token", None) or ""
        withdrawn = None
        # issue #3216: a yes is minted per operator's asking, so the NO to the
        # question withdraws each one still standing for it
        for entry in self._ledger:
            if entry["hash"] != ticket_hash or entry["consumed"]:
                continue
            entry["consumed"] = True
            entry["revoked"] = True
            withdrawn = entry["requestId"]
            wal = self._approval_wal()
            if wal is not None:
                wal.record_approval_revoked(withdrawn)
        self._ticket_refusals[ticket_hash] = {
            "by": by, "reason": (str(reason).strip() if reason else ""),
            "round": self._ticket_rounds.get(ticket_hash, 1),
            "at": self._now_ms()}
        return {"revoked": True, "hash": ticket_hash,
                "candidateHash": ticket.get("candidateHash"),
                "component": ticket.get("component"), "by": by,
                "outcome": "refused", "withdrewApproval": withdrawn,
                "note": ("the re-issue this ticket is holding is refused once "
                         "and fires nothing; asking again opens a new question")}

    def quorum_state(self, ticket_hash: str) -> dict:
        """The decision graph of an outstanding multi-party ticket, read-only: the
        required count, the named approvers, the votes counted so far and who cast
        them, the votes refused and why, and the outcome. Fail-closed like every
        other reader: an unknown hash is refused, and a ticket that demands no
        quorum reports that rather than inventing an empty graph."""
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            raise SessionError(
                f"unknown ticket hash {ticket_hash!r} - the server never issued it "
                f"(roadmap item 471, the outstanding-ticket table)")
        rule = self._ticket_approval_shape(ticket)
        if rule is None:
            return {"hash": ticket_hash, "component": ticket.get("component"),
                    "quorum": False,
                    "detail": "this ticket's approval rules name no approver set "
                              "and demand no quorum"}
        record = self._quorums.get(self._quorum_request_id(ticket_hash))
        if record is None:
            return {"hash": ticket_hash, "component": ticket.get("component"),
                    "quorum": rule.is_quorum(), "require": rule.require,
                    "approvers": list(rule.approvers), "rule": rule.quorum_text(),
                    "outcome": None, "counted": 0, "votes": [],
                    "refusals": [], "detail": "no vote has been recorded for this "
                                              "round yet"}
        refusals = [
            {"action": row.get("action"), "reason": row.get("reason"),
             "voter": row.get("voter")}
            for row in self._approval_records
            if row.get("record") == "quorum-refused"
            and row.get("requestId") == record["requestId"]]
        return {"hash": ticket_hash, "component": record["component"],
                "quorum": rule.is_quorum(), "requestId": record["requestId"],
                "round": record["round"], "require": record["require"],
                "approvers": list(record["approvers"]), "rule": record["rule"],
                "proposer": record["proposer"], "openedAt": record["openedAt"],
                "expiresAt": record["expiresAt"], "outcome": record["outcome"],
                "satisfiedBy": record["satisfiedBy"],
                "counted": self._counted(record),
                "outstanding": [name for name in record["approvers"]
                                if name not in record["votes"]],
                "votes": [dict(row) for row in record["votes"].values()],
                "refusals": refusals,
                **({"override": record["override"]}
                   if record.get("override") else {})}

    # -- item 471 Slice 2: the admission receipt -------------------------------
    #
    # The decision graph says how the question closed. The RECEIPT says which
    # crossing spent the authority that closing minted, and carries the whole
    # graph with it in one hash-bound artifact. It is derived from the durable
    # rows rather than written as a tenth row (`revl.mcp.quorum` says why), so it
    # can be re-derived and refuted; nothing here is a second source of truth.

    def _mint_admission_receipt(self, entry: dict) -> dict | None:
        """Mint the admission receipt for a spend of `entry`, or None when the
        spend was not a multi-party decision's (a single-party yes, a grant, a
        distilled rule). Called from the two durable spend sites, after the
        `approval-consumed` record and before the fire.

        Idempotent per request id: consume-before-fire spends an entry exactly
        once, and a second call for the same id keeps the receipt the first one
        minted rather than re-dating it."""
        request_id = entry.get("requestId")
        decision = self._quorums.get(request_id)
        if decision is None or decision.get("outcome") != "satisfied":
            return None
        existing = self._quorum_receipts.get(request_id)
        if existing is not None:
            return existing
        receipt = _quorum.build_receipt(
            decision, entry, self._approval_records,
            consumed_at=self._now_ms())
        self._quorum_receipts[request_id] = receipt
        return receipt

    def quorum_receipt(self, ticket_hash: str) -> dict | None:
        """The admission receipt for this ticket's current round, or None when the
        decision's authority has not been spent at a crossing yet. Read-only."""
        return self._quorum_receipts.get(self._quorum_request_id(ticket_hash))

    def verify_quorum_receipt(self, receipt: dict) -> dict:
        """Re-derive `receipt` from this session's decision graph and ledger and
        report the verdict (`{"ok", "reasons"}`). A receipt whose binding, rule or
        decision disagrees with the rows it claims to summarize is REFUSED, which
        is what makes a derived receipt safe to hand out: it cannot assert a
        candidate hash, a vote or an outcome the record does not carry."""
        request_id = (receipt.get("binding") or {}).get("requestId")
        entry = next((e for e in self._ledger
                      if e.get("requestId") == request_id), None)
        return _quorum.verify_receipt(
            receipt, self._quorums.get(request_id), entry,
            self._approval_records)

    def _mint_ticket_entry(self, ticket: dict, *, proposer: str,
                           operator: str | None = None,
                           quorum: dict | None = None) -> dict:
        """Mint the single-use ledger entry an answered ticket authorizes, and the
        `approval-granted` WAL record that makes it durable.

        Shared by the single-approver path (`approve_ticket`) and the multi-party
        one (a quorum that reached its count), so both mint the identical shape:
        one entry bound to the ticket hash, the reach-closure candidate hash, the
        component, the round and the session, single-use, consumed durably before
        the fire. `operator` names who answered (defaulting to the session's bound
        operator); `quorum`, when the decision was multi-party, is spliced into the
        granted record so the audit can see that several votes, or one override,
        closed it, and never has to infer it.

        Issue #3216: `proposer` is the one operator whose asking this yes
        answers and the only one that may spend it. The round is that asking's
        own, and the asking leaves the pending set."""
        ticket_hash = ticket["hash"]
        pending = self._ticket_pending_raisers.get(ticket_hash, {})
        now = self._now_ms()
        # item 246, Slice 2: the ttl from the policy rule covering this ticket's
        # capabilities. The tightest (min) ttl over the covered required
        # capabilities bounds the token; None = session-end at the latest.
        ttl_ms = self._ticket_ttl_ms(ticket)
        # the round this yes answers, and a `requestId` distinct per round. The
        # audit joins `approval-granted` -> `approval-consumed` -> the emission on
        # `requestId`, so two yeses to the same repeated question have to be two
        # ids or the join cannot say which spend belongs to which decision. Round
        # 1 keeps the bare ticket hash, so the id every existing session and WAL
        # carries is unchanged.
        round_ = pending.pop(proposer, None) \
            or self._ticket_rounds.get(ticket_hash, 1)
        self._show_pending_raisers(ticket_hash)
        request_id = ticket_hash if round_ <= 1 \
            else f"{ticket_hash}#r{round_}"
        entry = {
            "requestId": request_id,
            "round": round_,
            "hash": ticket["hash"],
            "candidateHash": ticket["candidateHash"],
            "component": ticket["component"],
            "key": ticket.get("key"),
            "method": ticket.get("method"),
            "argsDigest": ticket.get("argsDigest"),
            "kind": ticket.get("kind"),
            "session": self._session_id,   # invariant 5: session-bound
            # issue #3216: the one operator whose asking this yes answers, and
            # the only one that may spend it
            "proposers": [proposer],
            "fields": {},           # the human's evidence (the language path fills)
            "grantedAt": now,
            "expiresAt": (now + ttl_ms) if ttl_ms is not None else None,
            "consumed": False,
        }
        self._ledger.append(entry)
        granted = {
            "requestId": entry["requestId"], "hash": entry["hash"],
            "candidateHash": entry["candidateHash"],
            "component": entry["component"], "kind": entry["kind"],
            **self._distillation_ledger_fields(ticket, operator=operator)}
        if any(entry["proposers"]):
            granted["proposers"] = entry["proposers"]   # issue #3216
        if quorum is not None:
            granted["quorum"] = quorum
        wal = self._approval_wal()
        if wal is not None:
            wal.record_approval_granted(granted)
        self._approval_records.append({"record": "approval-granted", **granted})
        # issue #1752: where this yes stands among the session's actions
        self._act_approvals.setdefault(len(self._actions), []).append(ticket_hash)
        return entry

    @staticmethod
    def _ticket_response(ticket: dict) -> dict:
        """The answer `approve_ticket` has always returned for a minted approval:
        the hash, the component, the key/method/kind a caller needs to re-issue the
        identical call, and the reach-closure candidate hash it is bound to."""
        response = {"approved": True, "hash": ticket["hash"],
                    "component": ticket["component"], "key": ticket.get("key"),
                    "method": ticket.get("method"), "kind": ticket.get("kind"),
                    "candidateHash": ticket["candidateHash"]}
        if any(ticket.get("proposers") or ()):
            # issue #3216: the operators this yes lets through, and only them
            response["proposers"] = list(ticket["proposers"])
        return response

    def approve_ticket(self, ticket_hash: str, *, vote: str = "approve",
                       proposer: str | None = None,
                       as_token: str | None = None,
                       as_secret: str | None = None,
                       as_proof: str | None = None) -> dict:
        """Mint a standing approval bound to an outstanding ticket (Decision 2/3).
        Refuses a hash the server never issued (the outstanding-ticket table) — an
        approval can only be minted for a question the server actually asked. The
        entry is single-use and bound to the ticket hash, the reach-closure
        candidate hash, the component, and the session; a `approval-granted` WAL
        record makes it durable.

        F5: one ticket ROUND mints AT MOST one approval. A duplicate
        `approve_ticket` call against the round it already answered — the
        identical action re-sent by a UI, a retried RPC — is an IDEMPOTENT NO-OP:
        it returns the SAME entry already minted rather than appending a second
        unconsumed ledger entry. Idempotent, not a refusal, because a legitimate
        re-send names a ticket hash it did not forge — the server itself issued
        it, and asking the same question twice should not read as an error to a
        caller that cannot tell its first request landed. The second call mints
        nothing new (no new `expiresAt`, no second WAL record, no second fireable
        ledger row), so a human's one yes still authorizes exactly one crossing:
        the per-entry single-use guarantee
        (`_find_standing_approval`/`_consume_approval`) becomes a per-ROUND
        guarantee too. The ticket stays in `self._tickets` (never retired)
        precisely so this idempotent path keeps recognizing it; retiring it would
        turn a benign resend into a confusing "unknown ticket hash" refusal
        instead.

        The round, not the hash for all time, is the unit — see `_issue_ticket`.
        A ticket hash is the identity of a QUESTION and repeats verbatim whenever
        the same crossing is attempted again with the same arguments, so scoping
        idempotency to the hash forever would make the second asking of any
        question unanswerable: the yes would come back as already-approved
        against an approval that was already spent, and the re-issued call would
        keep raising the same ticket with nothing left to consume. A new round
        opens only when the previous answer has been used up, so a resend that
        overlaps the answer it duplicates still lands on that answer's round and
        still mints nothing.

        Roadmap item 471: a ticket whose covering rule names approvers, or demands
        more than one (`require 2 of {a,b,c}`), is NOT answered here. A single yes
        cannot carry it, so the call is routed to `_cast_vote`, which counts
        distinct named votes and mints through the same `_mint_ticket_entry` this
        method uses. That keeps the two paths one protocol with one ledger and one
        set of invariants, and it is why a quorum approval is consumed at the
        crossing by the same `_find_standing_approval` / `_consume_approval` the
        single-approver path uses.

        Issue #3216: a yes is minted for ONE operator's asking, `proposer`, and
        only that operator spends it. It defaults to the raiser when a single
        identity has raised the ticket; when several have, a bare hash is
        refused (`_approved_proposer`) and the others keep their own asking
        pending. A resend naming the same proposer is the idempotent no-op."""
        self._refuse_if_halted("revl_approve")   # issue #2991
        ticket = self._tickets.get(ticket_hash)
        if ticket is None:
            raise SessionError(
                f"unknown ticket hash {ticket_hash!r} — the server never issued "
                f"it (or the generation changed and the outstanding-ticket table "
                f"was replaced). Re-issue the call to get a fresh ticket, then "
                f"approve that (item 246, the outstanding-ticket table)")
        rule = self._ticket_approval_shape(ticket)
        if rule is None:
            if vote != "approve" or as_token is not None \
                    or as_secret is not None or as_proof is not None:
                raise SessionError(
                    f"ticket {ticket_hash} names no approver set and demands no "
                    f"quorum, so it cannot be answered with a vote: approve it "
                    f"plainly (roadmap item 471)")
            proposer = self._approved_proposer(ticket_hash, proposer)
            existing = self._ledger_entry_for_ticket(ticket_hash, proposer)
            pending = proposer in self._ticket_pending_raisers.get(ticket_hash, {})
            if ticket_hash in self._ticket_refusals or (
                    not pending and existing is not None
                    and existing.get("revoked")):
                # issue #1553: a revoke closed this round, so no yes follows it
                raise SessionError(
                    f"ticket {ticket_hash} was revoked in this round, so it "
                    f"cannot be approved: the re-issue it holds is refused. The "
                    f"next asking of the crossing opens a new round, which can "
                    f"be approved")
            if not pending:
                if existing is not None:
                    return self._ticket_response(existing)
                raise SessionError(
                    f"ticket {ticket_hash} has no asking by "
                    f"{_raiser_name(proposer)} for a yes to answer (issue "
                    f"#3216). Re-issue the call for a fresh ticket")
            self._refuse_self_approval(ticket_hash)
            return self._ticket_response(
                self._mint_ticket_entry(ticket, proposer=proposer))
        return self._cast_vote(ticket, rule, vote=vote, as_token=as_token,
                               as_secret=as_secret, as_proof=as_proof)

    def _approved_proposer(self, ticket_hash: str, proposer: str | None) -> str:
        """Issue #3216: the one operator whose asking a yes to this ticket
        answers. A yes is spent only by the operator it names, so when two
        operators have raised the same call the approver has to say which one;
        a bare hash is accepted only while a single identity has raised it."""
        raisers = self._ticket_proposers.get(ticket_hash) or set()
        if proposer is not None:
            if proposer not in raisers:
                raise SessionError(
                    f"ticket {ticket_hash} was not raised by operator "
                    f"`{proposer}`, so a yes cannot be minted for it (issue "
                    f"#3216). Raised by: {_raiser_list(raisers)}")
            return proposer
        if len(raisers) == 1:
            return next(iter(raisers))
        if not raisers:
            raise SessionError(
                f"ticket {ticket_hash} has no recorded raiser, so no operator "
                f"can be named to spend a yes (issue #3216). Re-issue the call "
                f"for a fresh ticket")
        waiting = [t for t in self._ticket_pending_raisers.get(ticket_hash, {})]
        raise SessionError(
            f"ticket {ticket_hash} was raised by more than one operator "
            f"({_raiser_list(raisers)}), and a yes is spent only by the one it "
            f"names (issue #3216): pass `proposer` naming one of them. Still "
            f"waiting for a yes: {_raiser_list(waiting) or 'none'}")

    def _refuse_self_approval(self, ticket_hash: str) -> None:
        """Issue #1706: under `approval_separation`, the identity that raised a
        ticket cannot be the one that approves it. The identity is the bound
        operator's token, which over `revl mcp serve --http` is the
        authenticated caller of each request; with no operator profile it is the
        session itself, which therefore can never answer its own ticket."""
        if not self.approval_separation:
            return
        approver = self._operator_token()
        raisers = self._ticket_proposers.get(ticket_hash)
        if raisers is None:
            # every ticket is issued through `_issue_ticket`, which names its
            # raiser; one that is not named cannot be shown to be someone else's
            raise SessionError(
                f"ticket {ticket_hash} has no recorded raiser, so it cannot be "
                f"shown that this identity did not raise it (issue #1706). "
                f"Re-issue the call for a fresh ticket")
        if approver not in raisers:
            return
        who = f"operator `{approver}`" if approver else \
            "this session (no operator profile is bound)"
        raise SessionError(
            f"ticket {ticket_hash} was raised by {who}, and the identity that "
            f"raised a ticket cannot approve it (issue #1706, separation of "
            f"duties). Approval needs a separate operator identity: serve with "
            f"`--http HOST:PORT --operator-profile PROFILE` and approve as an "
            f"operator granted `approve` (docs/harness-gate-guide.md)")

    # -- item 344: session-scoped standing capability grants ----------------

    def _grant_covers(self, grant: dict, capability: str) -> bool:
        """The grant-coverage predicate for the AUTO-APPROVE path
        (`_find_standing_grant` via `_live_grant_for`). A standing grant covers a
        class-(c) crossing capability iff the crossing is AT OR BELOW the grant in
        the one partial order (`cap_order.covers(grant, crossing)`): same token,
        and the crossing narrows every parameter the grant binds.

        Item 294 Slice 2 widens this WITHIN a token's cone only. A grant minted
        for `fs.write(path="/tmp")` covers a `fs.write(path="/tmp/job-42")`
        crossing (containment) and does NOT cover bare `fs.write` (that would be
        widening). The F1 property is preserved by clause 1 (token identity): a
        grant for token A never covers token B, distinct tokens stay discrete. A
        bare-token grant `Cap(T, ())` tops its cone, so it covers every crossing
        on token T — bit-for-bit today's identity comparison for the parameter-
        free grants every existing test mints. Grant liveness (component /
        candidate hash / session / expiry / uses) is a separate axis, applied by
        `_live_grant_for` at the crossing.

        Item 470 stage 1 routes the comparison through `intent.refine`: the grant
        is the DECLARATION (its resource cone plus the ceilings it stated, which
        `_mint_grant` now keeps on `declaredCeilings` instead of dropping) and the
        crossing is the ACTION (its own cone plus the amounts its spelling
        states). Additive by construction — a grant that states no ceiling and a
        crossing that spends none reduce to exactly the `covers` comparison above,
        so every parameter-free and resource-only grant is bit-for-bit unchanged.

        What it ADDS is the ceiling dimension this gate never had. `covers` reads
        a parameter bound only on the crossing as free on the wider side, so a
        grant admitted a crossing declaring ANY budget at all, including one the
        grant never bounded; and an unmetered ceiling the operator DID state
        (`size`, `time`) was erased at mint and bounded nothing afterwards. Both
        now go through `refine`'s fail-closed reading: a spend above a stated
        bound is refused, a spend on a bound the grant does not state is refused,
        and a crossing that states no amount against a stated bound is refused.
        Refused here means the crossing PROMPTS single-use, never that it is
        admitted, so the finding is always "this crossing cannot be shown to
        refine the grant".

        Issue #1098: the GATE no longer reads the decision through this bool.
        `_live_grant_for` calls `_grant_refusal` and keeps the object, because
        the prompt it is about to raise has to say WHICH declaration the
        crossing left, and a boolean carries no such sentence. This stays the
        one-line reading of that same finding for a caller that wants only the
        answer — the predicate the design notes name, and the one the revoke
        path's `_grant_within` is the role-swap of."""
        return self._grant_refusal(grant, capability) is None

    def _grant_refusal(self, grant: dict, capability: str):
        """WHY this grant does not cover that class-(c) crossing, as the
        `intent.Refusal` naming the declaration it violated — or None when it
        does cover it. `_grant_covers` is this predicate read as a bool.

        Item 470's exit criterion is a refusal that names THE INTENT IT
        VIOLATED, and a bare predicate cannot carry one, so the finding is built
        here and the boolean is derived from it rather than the other way round.
        The refusal's `message`/`hint` render in `errors.RevlError`'s shape, so
        the stage that surfaces it on the prompt introduces no second convention.

        That stage is `_find_standing_grant`, which writes these findings onto
        the ticket it is about to raise as `standingGrantRefusals` (issue #1098).
        It is the reason this method exists at all: until it was wired, the
        refusal was built here, read as a bool by `_grant_covers`, and dropped
        one call before the prompt that needed it, so an operator whose standing
        grant was exceeded saw an ordinary single-use question with nothing
        saying they had already granted something narrower."""
        declared = _gate_intent(grant["capability"],
                                grant.get("declaredCeilings"))
        crossing = _gate_action(capability)
        if declared is None or crossing is None:
            # a spelling `cap_order` cannot parse is never widened into a match:
            # only a byte-identical one, exactly `_cap_covers`' fallback.
            if grant["capability"] == capability:
                return None
            return _intent.Refusal(
                violation=_intent.Violation.EXTRA_CAPABILITY,
                dimension="object",
                declared=grant["capability"],
                requested=capability,
                message=(
                    f"the crossing capability {capability!r} and the standing "
                    f"grant {grant['capability']!r} cannot both be read as "
                    f"points in the capability order, so neither covers the "
                    f"other"),
                hint=(
                    "an uncomparable spelling is not a covered one (fail "
                    "closed): the crossing prompts for a single-use approval "
                    "instead (roadmap item 470)"))
        return _intent.refine(declared, crossing)

    def _grant_within(self, grant: dict, capability: str) -> bool:
        """The grant-coverage predicate for the REVOKE path
        (`revoke_standing_grant`). A revoke SPELLING retires a grant iff the grant
        is AT OR BELOW the revoke spelling (`cap_order.covers(spelling, grant)`):
        revoking `fs.write(path="/tmp")` retires every grant at or below it (its
        whole sub-cone: `fs.write(path="/tmp/job-42")`) and no other — not bare
        `fs.write` (wider) and not a sibling `fs.write(path="/etc")`. Revoking the
        bare token retires the whole cone (every narrow grant under it). This is
        the SAME `covers` relation as `_grant_covers`, evaluated with the roles
        swapped, so find and revoke agree on the parameter-free grants exactly as
        the identity predicate did before Slice 2.

        Item 470 stage 1 routes this through `intent.refine` too, with the revoke
        SPELLING as the declaration and the GRANT as the thing compared against
        it, and with one projection the find path does not make: a ceiling the
        revoke spelling does not state is dropped from the grant's side rather
        than read as a spend on an unstated bound. The direction is why. On the
        find path an unproven crossing must refuse, and refusing prompts. On the
        revoke path a grant that is NOT retired keeps auto-approving, so a revoke
        that retires fewer grants than the operator named is the fail-OPEN
        direction, and `refine`'s "an amount against an unstated bound is
        refused" rule would have made a bare-token revoke retire nothing at all
        the moment a grant stated a ceiling.

        That is also the hole this closes. `_mint_grant` erases a ceiling out of
        the stored spelling, and this predicate compared the operator's revoke
        spelling UNERASED, so `covers` demanded a parameter the stored grant could
        no longer bind: revoking `model.complete(calls=3)` — the very spelling the
        grant was minted with — matched nothing and returned a typed
        `{"revoked": true, "count": 0}` while the grant went on auto-approving.
        The change is monotone: a revoke spelling that states no ceiling compares
        exactly as before, and one that does can now only retire MORE."""
        spelling = _gate_intent(capability, None)
        if spelling is None:
            return capability == grant["capability"]
        try:
            held_cap = cap_order.parse_stored_cap(grant["capability"])
        except cap_order.CapError:
            return capability == grant["capability"]
        _obj, own = cap_order.split_ceilings(held_cap)
        bounds = dict(own)
        bounds.update(grant.get("declaredCeilings") or {})
        stated = dict(spelling.ceilings)
        held = _gate_action(
            grant["capability"],
            {name: value for name, value in bounds.items() if name in stated})
        if held is None:
            return capability == grant["capability"]
        return _intent.refine(spelling, held) is None

    def _grant_spelling(self, grant: dict) -> str:
        """The spelling the operator STATED when this grant was minted: the
        stored resource cone with the ceilings `_mint_grant` erased out of it
        (`declaredCeilings`) put back.

        The stored `capability` on its own is not what the operator read — a
        grant minted `fs.write(path="/tmp", size="1MB")` stores as
        `fs.write(path="/tmp")` — and a prompt whose job is to say WHAT THEY
        GRANTED has to say it in the words they granted it in, or the sentence
        names a narrower declaration than the one they made. Falls back to the
        stored text for a spelling `cap_order` cannot parse, the same additive
        fallback both coverage predicates keep."""
        declared = grant.get("declaredCeilings") or {}
        if not declared:
            return grant["capability"]
        try:
            cap = cap_order.parse_stored_cap(grant["capability"])
        except cap_order.CapError:
            return grant["capability"]
        if any(name in dict(cap.params) for name in declared):
            return grant["capability"]   # the erasure did not happen: as stored
        # `Cap` directly, not `make_cap`: the stored valuation is ALREADY
        # canonical (a `path` is a component tuple by then, not the string
        # `make_cap` would re-canonicalize), and the declared ceilings are the
        # ints `split_ceilings` peeled off. Re-canonicalizing a canonical value
        # raises, which is how this first shipped rendering the erased cone with
        # the operator's ceiling silently missing from it.
        params = tuple(sorted(tuple(cap.params) + tuple(declared.items())))
        try:
            spelling = cap_order.Cap(cap.token, params).to_str()
            # and it has to be a spelling the order can READ back. Building the
            # `Cap` directly skips `make_cap`'s admission rules, so the
            # round-trip is what keeps this from putting text on a prompt that
            # is not a capability (`*` tops the order and carries no parameter,
            # so `*(calls=2)` is not a thing an operator could have granted).
            cap_order.parse_stored_cap(spelling)
        except (cap_order.CapError, KeyError, TypeError):
            return grant["capability"]
        return spelling

    def _grant_refusal_note(self, grant: dict, capability: str,
                            refusal) -> str:
        """One line of the prompt's "you already granted something narrower"
        explanation: the declaration this operator made, the crossing that does
        not refine it, and the `intent.Refusal` saying which dimension it
        exceeded. `refusal` renders in `errors.RevlError`'s message-plus-hint
        shape (`Refusal.__str__`), so this introduces no second convention."""
        request_id = grant.get("requestId")
        named = f" ({request_id})" if request_id else ""
        return (
            f"you hold a standing grant for `{self._grant_spelling(grant)}`"
            f"{named}, and this crossing's `{capability}` is not within it, so "
            f"the grant does not answer for it and you are being asked again: "
            f"{refusal}")

    def _live_grant_for(self, capability: str, ticket: dict, now: int,
                        refusals_out: list | None = None,
                        prefer: str | None = None):
        """The first LIVE standing grant covering `capability` under this ticket's
        live closure: `_grant_covers` on the minted key, the same component and
        reach-closure candidate hash (invariants 4/5), the same session, unexpired
        (clock checked HERE, not at mint — invariant 3), and uses remaining. None
        when nothing live covers it. A swap that changed the closure recomputes a
        different candidate hash, so a stale grant fails here with no revocation
        bookkeeping (the same trick as the Slice-1 token).

        `refusals_out`, when given, collects `(grant, refusal)` for every grant
        that is live on every OTHER axis and fails only on coverage — the
        `intent.Refusal` `_grant_refusal` already builds and `_grant_covers`
        reads as a bool. That finding is what `_find_standing_grant` puts on the
        ticket, so an operator whose standing grant was exceeded reads WHY the
        prompt came back instead of an ordinary single-use question (issue
        #1098). The coverage test is therefore evaluated LAST rather than first:
        the clauses are conjunctive, so the result is unchanged, but a refusal
        collected for a grant that is expired, spent, or minted for another
        deputy would name a declaration that is not standing any more, which is
        a worse sentence than none.

        `prefer` (item 442, issue #2693) names the grant a DELEGATED crossing is
        made under: it is tried first, so an operator grant that happens to sit
        earlier in the ledger cannot answer, and be spent, in place of the lease
        the delegation was handed over under. Nothing else changes: a preferred
        grant that is not live or does not cover is skipped like any other."""
        ordered = self._grants if prefer is None else (
            [g for g in self._grants if g.get("requestId") == prefer]
            + [g for g in self._grants if g.get("requestId") != prefer])
        for g in ordered:
            if g["consumed"]:
                continue
            if g["component"] != ticket["component"]:
                continue                 # invariant 5: minted for another deputy
            if g["candidateHash"] != ticket["candidateHash"]:
                continue                 # invariant 4: the closure changed under it
            if g["session"] != self._session_id:
                continue                 # invariant 5: cross-session replay
            if self._expired(g, now):
                continue                 # invariant 3: expired at the crossing
            remaining = g.get("remainingUses")
            if remaining is not None and remaining <= 0:
                continue                 # uses exhausted
            refusal = self._grant_refusal(g, capability)
            if refusal is not None:
                # a grant for A does not cover B — and WHY not, kept rather than
                # discarded with the boolean it was derived from.
                if refusals_out is not None:
                    refusals_out.append((g, refusal))
                continue
            return g
        return None

    def _find_standing_grant(self, ticket: dict, prefer: str | None = None):
        """Every LIVE standing grant needed to JOINTLY cover this class-(c)
        ticket, or None when even one class-(c) capability the ticket reaches has
        no live covering grant (fail-closed: the crossing then prompts single-use
        exactly as before). Returns a LIST (possibly one element) so the caller
        can spend a use of each grant involved.

        The ticket's class-(c) capability set is derived from its CROSSINGS
        (`classCCapabilities`), NOT the worst-class-over-reach `capabilities` fold.
        So a grant minted for one capability can never silently authorize a
        DISTINCT un-granted class-(c) capability the same call also reaches — the
        245/246-F1 over-coverage hole. Coverage per capability is `_grant_covers`,
        the identical predicate `revoke_standing_grant` retires by. Class-(a)/(b)
        capabilities need no grant (they are absent from `classCCapabilities`).
        Several live grants MAY jointly cover a multi-capability call, but EVERY
        class-(c) capability must be covered by some live grant.

        Issue #1098: when the answer is "no live grant covers it" and the reason
        is COVERAGE — the operator holds a live grant here and this crossing is
        outside it — the refusals `_live_grant_for` collected are written onto
        the ticket as `standingGrantRefusals`, capability -> sentence. That is
        the ticket the gate is about to raise, so the explanation reaches the
        prompt the operator actually reads. Before it, `_grant_refusal` built a
        full `intent.Refusal` naming the declaration the crossing violated,
        `_grant_covers` read it as a bool, and the text was dropped one call
        before the prompt that needed it: an operator who had already granted
        something narrower got an ordinary single-use question with nothing
        saying so. The field lands AFTER `build_ticket` computed `hash`, so the
        outstanding-ticket key and the ledger binding are byte-identical — the
        same additive discipline `resourceScopeRefusals` follows, and the same
        reason: the operator reads the wide-but-true fact plus the sentence
        naming what would change it.

        Nothing about the DECISION moves. A refusal is still a refusal, the
        crossing still prompts single-use, and a ticket with no live grant
        behind it carries no field at all."""
        class_c = ticket.get("classCCapabilities") or []
        if not class_c:
            return None  # no class-(c) capability to cover (fail-closed)
        # roadmap item 471: a rule that names approvers, or demands more than one,
        # is answered by VOTES and by nothing else. One operator's standing grant
        # is not N distinct named approvers, so it never covers such a crossing
        # (`_multi_party_rules` is the single predicate, and this is the only
        # grant primitive: `_live_grant_for` is reached from nowhere else).
        if self._multi_party_rules(ticket):
            return None
        # issue #1982: nor does one operator's standing grant cover a crossing
        # whose capability the bound policy marks never-standing. Refused at
        # mint (`_mint_grant`) so such a grant should not exist; refused here too
        # so one minted before the clause was bound - or carried across a
        # `dataclasses.replace` of the policy - stops covering the moment the
        # clause is in force, rather than outliving the policy that forbids it.
        if self._never_standing_rules(ticket):
            return None
        now = self._now_ms()
        grants: list[dict] = []
        seen: set[int] = set()
        notes: dict[str, str] = {}
        missing = False
        for cap in class_c:
            refused: list = []
            g = self._live_grant_for(cap, ticket, now, refusals_out=refused,
                                     prefer=prefer)
            if g is None:
                # a class-(c) capability with no live grant -> prompt. Keep
                # walking the rest: the operator is about to be asked about the
                # WHOLE crossing, and a prompt that explains one uncovered
                # capability while staying silent about the next one sends them
                # back for a second round of the same surprise.
                missing = True
                if refused:
                    notes[cap] = " ".join(
                        self._grant_refusal_note(g_i, cap, refusal)
                        for g_i, refusal in refused)
            elif id(g) not in seen:
                seen.add(id(g))
                grants.append(g)
        if missing:
            if notes:
                ticket["standingGrantRefusals"] = notes
            return None
        return grants

    def _consume_grant(self, grant: dict) -> int:
        """Spend one use of a standing grant durably BEFORE the crossing fires
        (Decision 3, consume-before-fire — the Slice-2 WAL ordering still
        applies). Decrements `remainingUses`; a grant whose uses hit zero is
        marked `consumed` so it never covers again. A crash between this
        `approval-consumed` record and the fire leaves consumed-but-unfired —
        fail-closed, exactly as for a single-use token."""
        remaining = grant.get("remainingUses")
        if remaining is not None:
            grant["remainingUses"] = remaining - 1
            if grant["remainingUses"] <= 0:
                grant["consumed"] = True
        self._grants_consumed += 1
        use = self._next_spend_use(grant["requestId"])
        wal = self._approval_wal()
        if wal is not None:
            wal.record_approval_consumed(grant["requestId"], use=use)
        return use

    # -- item 442 (issue #2693): delegated use, attribution and revocation ---

    def _delegation_grant(self, request_id: str, capability: str) -> dict:
        """Look up the delegation grant `request_id` and validate every axis of
        its liveness WITHOUT spending it.

        The delegation is a lookup key into this session's own ledger, never a
        bearer token, so every decision is read from state the ledger holds: the
        grant must exist here, be lease-tagged (a delegation is a lent lease, and
        nothing else may be spent as one), belong to this session, be unrevoked,
        unexpired at THIS crossing, and still belong to the generation its lender
        lent it from. A lapsed grant is marked revoked (and consumed, so it can
        no longer cover an ordinary crossing either) before the refusal: forward
        only, never resurrected.
        """
        grant = next((g for g in self._grants
                      if g.get("requestId") == request_id), None)
        if grant is None:
            raise SessionError(
                f"no standing grant `{request_id}` in this session's ledger: a "
                f"delegated reference is a lookup key into the receiver's own "
                f"ledger and is never a bearer token (item 442, issue #2693)")
        if not grant.get("lease"):
            raise SessionError(
                f"standing grant `{request_id}` is not a lease, so it cannot be "
                f"delegated: a delegation is a bounded, revocable view of a "
                f"held lease (item 442, issue #2693)")
        if grant.get("session") != self._session_id:
            raise SessionError(
                f"standing grant `{request_id}` was minted in another session: "
                f"a delegated use is never replayable across a session "
                f"boundary (item 442, issue #2693)")
        if grant.get("revoked"):
            raise SessionError(
                f"standing grant `{request_id}` was revoked, so the delegated "
                f"reference it backed no longer authorizes any crossing "
                f"(item 442, issue #2693)")
        now = self._now_ms()
        if self._expired(grant, now):
            self._retire_delegation(grant)
            raise SessionError(
                f"the lease behind standing grant `{request_id}` lapsed at "
                f"{grant.get('expiresAt')}, so the delegated reference it backed "
                f"is revoked and this crossing is refused (item 442, issue #2693)")
        if not self._lender_generation_live(grant):
            self._retire_delegation(grant)
            raise SessionError(
                f"the lender of standing grant `{request_id}` was swapped or "
                f"unloaded, so every delegation it handed out is revoked "
                f"(item 442, issue #2693)")
        remaining = grant.get("remainingUses")
        if remaining is not None and remaining <= 0:
            raise SessionError(
                f"standing grant `{request_id}` has no uses left, so the delegated "
                f"reference is exhausted and this crossing is refused "
                f"(item 442, issue #2693)")
        if not _delegation_covers(grant["capability"], capability):
            raise SessionError(
                f"standing grant `{request_id}` covers `{grant['capability']}`, "
                f"not `{capability}`: a delegated reference authorizes only the "
                f"surface it was minted for (item 442, issue #2693)")
        return grant

    @staticmethod
    def _retire_delegation(grant: dict) -> None:
        """Retire a delegation forward-only, so a row an operator reads as
        revoked can never cover an ordinary crossing either (`_live_grant_for`
        skips `consumed` even though it does not read `revoked`)."""
        grant["revoked"] = True
        grant["consumed"] = True

    def _delegation_subject(self, grant: dict, subject: str,
                            lender: "str | None") -> str | None:
        """Validate who may lend a grant and who may use it, without writing the
        attribution.

        The LENDER is the component that acquired and handed out this lease (the
        handle's holder), which can be distinct from the grant's own `component`:
        the lease's grant is bound to the CROSSING component the ticket bound
        (often the provider emitting the host op), while the delegating party is
        the activation body that minted the handle. One grant is lent by one
        party to one subject.
        """
        lender = lender or grant.get("lender") or grant.get("component")
        known_lender = grant.get("lender")
        if known_lender is not None and lender is not None \
                and known_lender != lender:
            raise SessionError(
                f"standing grant `{grant['requestId']}` was already delegated "
                f"by `{known_lender}`, so `{lender}` cannot lend it as well: "
                f"one grant is lent by the party that holds it "
                f"(item 442, issue #2693)")
        held_by = grant.get("subject")
        if held_by is not None and held_by != subject:
            raise SessionError(
                f"standing grant `{grant['requestId']}` is already lent to "
                f"`{held_by}`, so `{subject}` cannot use it: one delegation "
                f"names one subject (item 442, issue #2693)")
        return lender

    def _delegate_attribute(self, grant: dict, subject: str,
                            lender: "str | None") -> None:
        """Write the delegation record once: the lender, the subject, and the one
        chain link this depth admits (`from` the lender, `to` the subject,
        `narrowed` the granted parameters)."""
        lender = self._delegation_subject(grant, subject, lender)
        if grant.get("subject") is None:
            grant["subject"] = subject
            grant["lender"] = lender
            grant.setdefault("chain", []).append({
                "from": lender, "to": subject,
                "narrowed": _delegation_narrowed(grant["capability"])})

    def _delegate_use(self, request_id: str, subject: str,
                      capability: str, *, lender: str | None = None) -> int:
        """Spend one use of standing grant `request_id` FOR a second party.

        This is the ledger primitive: validate the lease grant
        (`_delegation_grant`), write the attribution once (`_delegate_attribute`)
        and spend through `_consume_grant`, so consume-before-fire and the WAL
        record are the lease's own. The runtime path is `delegate_begin`, which
        lets the ordinary class-(c) decision perform the spend so a provider
        method's OTHER class-(c) reach is decided too; this primitive is what
        covers the no-policy case and what the ledger tests drive directly.
        """
        grant = self._delegation_grant(request_id, capability)
        self._delegate_attribute(grant, subject, lender)
        return self._consume_grant(grant)

    def _lender_generation_live(self, grant: dict) -> bool:
        """Whether the grant's LENDER still holds the generation it lent from.

        The hash was taken over the ACQUIRING component's activation scope when
        the handle was minted (`_runtime_lease_acquire`), not over the grant's
        crossing scope: the grant's `component` is the crossing provider, and
        re-deriving that scope here both checks the wrong party and changes when
        the provider method's own reach changes. A swap that changes the lender's
        activation closure recomputes a different hash, so the delegation
        auto-revokes. A session with no class map (no policy bound) keeps the
        binding inert.
        """
        expected = grant.get("lenderGeneration")
        if expected is None:
            return True
        if self._class_map is None:
            return True
        return self._scope_hash(grant.get("lender")) == expected

    # -- item 251 Slice 2: distilled AutoApproveRule enforcement -------------

    def _glob_members(self, glob: str) -> frozenset[str]:
        """The component names currently selected by a rule's component glob
        (`fnmatchcase`, the same machinery every item-33 rule uses). The H1
        signature: a component ENTERING this set that was not in the reviewed
        blast set suspends the rule (§6 A1)."""
        # source the generation's components from the class map (set atomically
        # with the rules), so membership is correct even while `self.ir` is still
        # being assigned during load, and always names the live generation.
        ir = self._class_map.ir if self._class_map is not None else (self.ir or {})
        names = [c.get("name") for c in ir.get("components") or []]
        return frozenset(n for n in names if n and fnmatchcase(n, glob))

    def _glob_signatures(self, glob: str) -> dict:
        """The `{name: signature}` map of the components a rule's glob currently
        selects — the same membership `_glob_members` reads, carrying each
        member's CODE IDENTITY beside its name (item 334).

        The H1 bind snapshots the glob's membership as a set of NAMES. A name is
        not an identity: a generation whose author writes its own component names
        can put different code behind a reviewed one, and the name-set is then
        unchanged. `_component_signature` is what tells those two apart."""
        ir = self._class_map.ir if self._class_map is not None else (self.ir or {})
        return {c["name"]: _component_signature(c)
                for c in ir.get("components") or []
                if c.get("name") and fnmatchcase(c["name"], glob)}

    def _install_auto_approve_rules(self) -> None:
        """Materialize the bound policy's `AutoApproveRule`s into the live standing
        analog for this generation (item 251 Slice 2). Each entry carries the
        parsed rule caps (for the resource-scope `covers` check), the `admitting`
        taint set, a `remainingUses`/`expiresAt` bound, and the enumerated glob
        members it is REVIEWED against (the H1 bind). The reviewed set is snapshot
        the first time a rule is seen and PERSISTS across a swap (`_auto_reviewed`),
        so a swap that moves a new component into the glob is detected as growth.
        The spent BUDGET persists the same way (`_auto_spend`): re-materializing a
        rule is not a fresh grant of authority, so an exhausted `uses` bound stays
        exhausted and a lapsed `ttl` stays lapsed across the generations that did
        not re-review the rule.

        Inert when the policy names no `auto-approve` rule (`self._auto_rules`
        stays empty), so a composition with no distilled rule is byte-identical."""
        self._auto_rules = []
        pol = self.sandbox
        rules = getattr(pol, "auto_approve_rules", ()) if pol is not None else ()
        now = self._now_ms()
        for i, rule in enumerate(rules):
            key = rule.to_dsl()
            members = self._glob_members(rule.component)
            reviewed = self._auto_reviewed.get(key)
            if reviewed is None:
                reviewed = members
                self._auto_reviewed[key] = reviewed
            # item 334: the same snapshot, taken at the same first sighting, of
            # what the reviewed members ARE and not only what they are called.
            # Persisted on the same key and for the same reason as the name set
            # (re-snapshotting it each generation would let a later generation
            # re-review the rule for the operator).
            signatures = self._auto_reviewed_sig.get(key)
            if signatures is None:
                signatures = self._glob_signatures(rule.component)
                self._auto_reviewed_sig[key] = signatures
            try:
                caps = [cap_order.parse_cap(c) for c in rule.caps]
            except cap_order.CapError:
                continue  # a malformed rule cannot admit anything (fail-closed)
            spend = self._auto_spend.get(key)
            if spend is None:
                # first materialization: the budget is the rule's own and its
                # `ttl` window opens now. From here on the budget is STATE, not a
                # function of the rule text (see `_auto_spend`).
                spend = {
                    "remainingUses": rule.uses,
                    "expiresAt": (now + rule.ttl_ms) if rule.ttl_ms is not None
                    else None,
                    "consumed": False,
                }
                self._auto_spend[key] = spend
            self._auto_rules.append({
                "requestId": "auto:" + hashlib.sha256(
                    key.encode("utf-8")).hexdigest()[:16],
                "kind": "auto-approve-rule",
                "key": key,
                "rule": rule,
                "glob": rule.component,
                "realm": rule.realm,
                "caps": caps,
                "admitting": rule.admitting,
                "reviewedComponents": reviewed,
                "reviewedSignatures": signatures,
                "remainingUses": spend["remainingUses"],
                "expiresAt": spend["expiresAt"],
                "consumed": spend["consumed"],
                "suspended": False,
            })

    def _admission_taint_origins(self, component: str) -> frozenset[str] | None:
        """The crossing's taint origin set AT ADMISSION, or None when this tier has
        no honest source (design §2.2, §6 A2 H2 corollary). The static item-249
        over-approximation (`ClassMap.static_taint`, post-endorsement) is the floor
        on a tier with the audit; a session flagged as having no runtime/static
        value taint (`_runtime_taint_available = False`) returns None, and the
        caller substitutes EVERY taint-fold origin (fail-closed, over-prompt is safe),
        NEVER an empty set a `{} subset admitting` test would wave through."""
        if getattr(self, "_runtime_taint_available", True) is False:
            return None
        if self._class_map is None:
            return None
        return self._class_map.static_taint(component)

    def _auto_rule_suspended(self, entry: dict) -> bool:
        """Whether a distilled rule is suspended by a change in the blast set it
        was reviewed against — by GROWTH (§6 A1, the H1 fix) or by SUBSTITUTION
        (roadmap item 334).

        GROWTH: any component currently selected by the glob that was not in the
        reviewed blast set is a signature change: the rule is bound to the
        enumerated set it was distilled from, not to the open glob, so a new member
        suspends it and it must be re-offered - never silently auto-approved.

        SUBSTITUTION: any member whose CODE no longer digests to what it digested
        when the rule was reviewed. The growth check above compares NAMES, and a
        name is not an identity. Item 334's `Gate.propose` replaces the whole live
        composition with an agent-authored successor, and that author writes its
        own component names — so a candidate that calls itself by a reviewed
        component's name changes nothing the name-set can see, and inherits the
        standing authority an operator distilled over the code that used to hold
        that name. Item 334 slice 2 bounded the other half of the same scope, the
        `(component glob, realm)` pair the item-246/251 policy matches on: it
        refused a candidate its own REALM (G9), and said of the glob half that it
        "discriminates nothing against" an author who names its own components.
        This is that half, closed the only way it can be — by binding the review
        to what the component IS rather than to what it is called.

        Deliberately author-blind: it is not a rule about `propose`, it is a rule
        about the review, so it holds at every door that can move code behind a
        reviewed name (propose, the MCP inline `revl_swap`/`revl_load`, an
        operator's own edit) and it cannot fail open because a NEW door forgot to
        declare its authorship. An operator who genuinely changed that component
        re-reviews the rule, which is the same answer H1 already gives for a new
        member. A generation that re-materializes the identical composition — the
        common case, and every `uses`/`ttl` budget test — digests identically and
        stays live."""
        current = self._glob_members(entry["glob"])
        if current - entry["reviewedComponents"]:
            return True
        reviewed_sig = entry.get("reviewedSignatures") or {}
        return any(reviewed_sig.get(name) != signature
                   for name, signature in self._glob_signatures(
                       entry["glob"]).items())

    def _auto_rule_covers(self, entry: dict, ticket: dict, now: int) -> bool:
        """Whether one distilled rule auto-approves this class-(c) ticket, using the
        SAME predicates a hand-written rule is checked by (§2.2): the component
        glob, the realm scope, the resource-scope `covers` order over EVERY
        class-(c) capability, and the taint-subset gate with the H2 admission
        floor. Liveness (uses/expiry) and the H1 suspend are checked here too."""
        if entry["consumed"]:
            return False
        if self._expired(entry, now):
            return False
        remaining = entry.get("remainingUses")
        if remaining is not None and remaining <= 0:
            return False
        component = ticket.get("component", "")
        if not fnmatchcase(component, entry["glob"]):
            return False
        # H1: a grown glob suspends the whole rule (fail-closed, re-offer).
        if self._auto_rule_suspended(entry):
            entry["suspended"] = True
            return False
        # roadmap item 471: a rule carrying the multi-party clause is answered by
        # VOTES and by nothing else, so no distilled rule covers a crossing it
        # gates (`_multi_party_rules` is the single predicate). Checked AFTER the
        # H1 suspend above so a grown glob is still latched as suspended.
        if self._multi_party_rules(ticket):
            return False
        # issue #1982: nor does a distilled rule cover a crossing whose capability
        # the policy marks never-standing - a distilled rule IS standing
        # auto-approval, so admitting one here would be the way around a
        # mint-only refusal. Checked at evaluation as well as at apply, so a rule
        # that predates the clause (or arrived across a `dataclasses.replace`)
        # stops covering rather than staying live.
        if self._never_standing_rules(ticket):
            return False
        if entry["realm"] is not None \
                and entry["realm"] != ticket.get("realm", ""):
            return False
        # every class-(c) capability the crossing reaches must be COVERED by some
        # rule cap in the item-294 order - a host-scoped rule never admits a send
        # to another host (the N1 fix, enforced by `covers`).
        class_c = ticket.get("classCCapabilities") or []
        if not class_c:
            return False
        for cap_str in class_c:
            try:
                crossing = cap_order.parse_stored_cap(cap_str)
            except cap_order.CapError:
                return False
            if not any(cap_order.covers(rc, crossing) for rc in entry["caps"]):
                return False
        # the taint-subset gate with the H2 floor (§2.2, §6 A2 H2 corollary): an
        # UNKNOWN admission taint (None - a tier with no honest source) is treated
        # as EVERY taint-fold origin (fail-closed, over-prompt is safe), NEVER an empty
        # set a `{} subset admitting` test would wave through. A KNOWN set (from the
        # static over-approximation, possibly empty for a clean crossing) is used
        # as-is, so a genuinely untainted send still auto-approves.
        from ..policy import TAINT_FOLD_ORIGINS  # noqa: PLC0415
        raw = self._admission_taint_origins(component)
        admission = TAINT_FOLD_ORIGINS if raw is None else raw
        return admission <= entry["admitting"]

    def _find_auto_approve(self, ticket: dict):
        """The first LIVE distilled rule that auto-approves this class-(c) ticket,
        or None (the crossing then prompts, exactly as before - fail-closed). A
        single rule must cover EVERY class-(c) capability the crossing reaches, so
        a distilled rule can never silently authorize a capability outside the text
        an operator reviewed."""
        if not self._auto_rules:
            return None
        now = self._now_ms()
        for entry in self._auto_rules:
            if self._auto_rule_covers(entry, ticket, now):
                return entry
        return None

    def _consume_auto_rule(self, entry: dict) -> int:
        """Spend one use of a distilled rule durably BEFORE the crossing fires
        (consume-before-fire, reusing the 344 WAL ordering). A `uses`-bounded rule
        decrements `remainingUses` and marks `consumed` at zero, so an applied rule
        cannot double-fire and a crash between this `approval-consumed` record and
        the fire re-prompts (fail-closed). An unbounded rule records the spend for
        the audit join without a counter.

        The decremented counter is written back into `_auto_spend`, the budget's
        persistent home, so the next generation's re-materialization carries the
        spend forward instead of renewing it (`_persist_auto_spend`, which the
        activation gate's two-phase path also calls -- one writer, so the two
        paths cannot drift). Without that write-back the `approval-consumed`
        record is durable while the counter it records is not, and any swap (or
        `rollback`/`undo`, which route through it) re-arms a rule the operator
        had exhausted."""
        remaining = entry.get("remainingUses")
        if remaining is not None:
            entry["remainingUses"] = remaining - 1
            if entry["remainingUses"] <= 0:
                entry["consumed"] = True
        self._persist_auto_spend(entry)
        self._auto_consumed += 1
        use = self._next_spend_use(entry["requestId"])
        wal = self._approval_wal()
        if wal is not None:
            wal.record_approval_consumed(entry["requestId"], use=use)
        return use

    def mint_standing_grant(self, *, ticket_hash: str | None = None,
                            capability: str | None = None,
                            uses: int | None = None,
                            ttl_ms: int | None = None) -> dict:
        """Mint a SESSION-SCOPED STANDING GRANT (roadmap item 344, fork b).

        Unlike `approve_ticket` — which binds ONE ticket hash single-use, so it
        covers only the identical call — a standing grant is keyed by a
        CAPABILITY and its reach-closure candidate hash, so it covers every
        class-(c) call reaching that capability under the same closure (differing
        args included) until its uses are exhausted or its TTL lapses. This is
        the missing shape the harness measurement found: the shell-escape session
        (n repeat `term.shell` crossings) mints one grant and auto-approves the
        rest instead of prompting per call.

        Two ways to name what is granted, both resolving to the same key:

          * from an OUTSTANDING TICKET (`ticket_hash`): the ticket already
            carries the resolved capabilities, the component, and the candidate
            hash. When the ticket reaches exactly one capability it is used; when
            it reaches several, `capability` must name which to widen.
          * PROACTIVELY against a `capability` (no ticket): the live class map
            resolves it to its class-(c) crossing target. An unknown capability,
            or one reachable via more than one distinct closure, is refused
            rather than minting an under- or over-scoped grant.

        Bounded by construction: at least one of `uses`, `ttl_ms`, or a policy
        `requires approval ttl` rule must bound the grant — an unbounded standing
        grant is refused. Gated (in the mcp verb dispatch) by the `approve`
        operator verb, exactly as `approve_ticket`.

        Roadmap item 471: refused outright when the crossing's covering rule
        names approvers or demands more than one, on BOTH routes. Such a rule is
        answered by votes, and one operator's standing authority is not N
        distinct named approvers (`_multi_party_rules`).

        The ONE route such a rule keeps is the `kind='lease'` ticket an
        `effect lease` raised: the lease gate mints that grant itself, off the
        SATISFIED decision for that very ticket (`_decision_authorizes_grant`),
        and never off anything an operator sent. This verb passes no `decision`,
        so the public mint can never take that route."""
        self._refuse_self_grant(ticket_hash)
        grant = self._mint_grant(ticket_hash=ticket_hash, capability=capability,
                                 uses=uses, ttl_ms=ttl_ms)
        self._act_grants += 1    # issue #1752: a counterfactual does not model it
        return grant

    def _refuse_self_grant(self, ticket_hash: str | None) -> None:
        """Issue #1706: under `approval_separation` a standing grant is the
        same yes as an approval, so it follows the same rule. A grant named
        from a ticket cannot be minted by the identity that raised that ticket,
        and a proactive grant cannot be minted with no operator profile bound:
        the only identity then is the session whose crossings it would admit."""
        if not self.approval_separation:
            return
        if ticket_hash is not None:
            self._refuse_self_approval(ticket_hash)
            return
        operator = getattr(self, "operator", None)
        if operator is not None and any(
                g.allow and g.covers_verb("call")
                for g in getattr(operator, "grants", ())):
            raise SessionError(
                f"operator `{operator.token}` may make calls, so a standing "
                f"grant it mints proactively would approve its own class-(c) "
                f"crossings (issue #1706, separation of duties). Mint it as an "
                f"operator granted `approve` but not `call`, or name the ticket "
                f"`hash` another operator raised")
        if not self._operator_token():
            raise SessionError(
                "no operator profile is bound, so a standing grant minted here "
                "would let this session approve its own class-(c) crossings "
                "(issue #1706, separation of duties). Mint it as a separate "
                "operator: serve with `--http HOST:PORT --operator-profile "
                "PROFILE` and grant `approve` to that operator "
                "(docs/harness-gate-guide.md)")

    def _mint_grant(self, *, ticket_hash: str | None = None,
                    capability: str | None = None, uses: int | None = None,
                    ttl_ms: int | None = None,
                    decision: dict | None = None) -> dict:
        """The ONE implementation behind the standing-grant mint.

        `decision` is the item-471 lease bridge and is deliberately NOT part of
        the public signature: it is the live, satisfied ledger entry for a
        multi-party `kind='lease'` ticket, passed only by `_enforce_lease_gate`,
        and it is re-verified here rather than trusted
        (`_decision_authorizes_grant`). Every other caller passes nothing, so a
        multi-party rule refuses them exactly as it did before the bridge."""
        if uses is not None:
            if not isinstance(uses, int) or isinstance(uses, bool) or uses < 1:
                raise SessionError(
                    "`uses` must be a positive integer — the number of class-(c) "
                    "crossings this standing grant may auto-approve")
        if ttl_ms is not None and (not isinstance(ttl_ms, int)
                                   or isinstance(ttl_ms, bool) or ttl_ms < 1):
            raise SessionError(
                "`ttlMs` must be a positive integer (milliseconds) — the window "
                "over which this standing grant stays live")

        component: str | None = None
        candidate_hash: str | None = None
        policy_ttl: int | None = None
        is_lease = False
        # the capabilities whose covering rules decide whether this crossing may
        # be answered by one operator's standing authority at all (item 471).
        shape_caps: list = []

        if ticket_hash is not None:
            ticket = self._tickets.get(ticket_hash)
            if ticket is None:
                raise SessionError(
                    f"unknown ticket hash {ticket_hash!r} — the server never "
                    f"issued it (or the generation changed and the outstanding-"
                    f"ticket table was replaced). Re-issue the call for a fresh "
                    f"ticket, then mint the grant against that (item 246, the "
                    f"outstanding-ticket table)")
            # item 294 Slice 2: a lease ticket carries the lease's own bounds
            # (`leaseTtlMs`/`leaseUses`) so approving it mints a grant bounded
            # exactly as the source `effect lease … ttl … uses …` declared,
            # without the operator re-spelling them. The grant is tagged `lease`
            # so the acquire resolves it and the disposer revokes it.
            if ticket.get("kind") == "lease":
                is_lease = True
                if uses is None:
                    uses = ticket.get("leaseUses")
                if ttl_ms is None:
                    ttl_ms = ticket.get("leaseTtlMs")
            # item 427 F3: mint against the SPELLINGS THE OPERATOR WAS SHOWN.
            # `capabilities` is the worst-class-over-reach fold and holds BARE
            # tokens; `classCCapabilities` is the class-(c) subset carrying the
            # resource-bound spellings the ticket renders and `_find_standing
            # _grant` enforces. Reading the former meant `revl_approve(hash=…,
            # uses=N)` with no explicit capability minted bare `http_post` off a
            # ticket reading `http_post(host="api.stripe.com")`: the bare token
            # TOPS the cone, so the grant then auto-approved a send to any host.
            # That contradicted `_grant_covers`'s own docstring. Now the two
            # agree: the string minted is a string the operator read.
            caps = ticket.get("classCCapabilities") or []
            if capability is None:
                if len(caps) != 1:
                    raise SessionError(
                        f"this ticket reaches {len(caps)} class-(c) capabilities "
                        f"({', '.join(caps) or 'none'}) — name which one to "
                        f"widen into a standing grant via `capability`")
                capability = caps[0]
            elif not any(_cap_covers(c, capability) for c in caps):
                raise SessionError(
                    f"capability {capability!r} is not on this ticket's class-(c) "
                    f"reach ({', '.join(caps) or 'none'}): a grant may only "
                    f"narrow a capability the crossing actually reaches, never "
                    f"widen past it (item 294: the mint must be at or below a "
                    f"declared crossing cone; item 427 F3: at or below the "
                    f"resource-bound spelling the ticket SHOWED, so a grant can "
                    f"never top the cone the operator read). To grant a wider "
                    f"cone, mint proactively against the declared capability "
                    f"with `revl_approve(capability=…)` instead of this ticket")
            component = ticket["component"]
            candidate_hash = ticket["candidateHash"]
            policy_ttl = self._ticket_ttl_ms(ticket)
            shape_caps = ticket.get("capabilities") or []
        elif capability is not None:
            if self._class_map is None:
                raise SessionError(
                    "no approval policy is active, so there is no class map to "
                    "resolve a capability grant against — load under "
                    "`--approval-policy`")
            targets = self._class_map.crossings_for_capability(capability)
            if not targets:
                raise SessionError(
                    f"capability {capability!r} is not a live class-(c) crossing "
                    f"in this generation — nothing to grant (a witnessed or "
                    f"deferred capability never prompts, so it needs no grant)")
            if len(targets) > 1:
                comps = sorted({t["component"] for t in targets})
                raise SessionError(
                    f"capability {capability!r} is reachable via {len(targets)} "
                    f"distinct closures (components {', '.join(comps)}) — mint "
                    f"from an outstanding ticket to bind the exact crossing "
                    f"rather than an ambiguous proactive grant")
            component = targets[0]["component"]
            candidate_hash = targets[0]["candidateHash"]
            shape_caps = targets[0].get("capabilities") or []
        else:
            raise SessionError(
                "provide a `capability` (+ `uses`/`ttlMs`) to mint a standing "
                "grant, or a ticket `hash` to mint one from an outstanding "
                "class-(c) ticket")

        # roadmap item 471: the mint is refused HERE, at the source, for BOTH
        # ways of naming what is granted (an outstanding ticket and a proactive
        # capability), so that no standing grant for a quorum-gated crossing can
        # ever exist for a later crossing to match. A standing grant is ONE
        # operator's authority recorded once (item 344), and one operator is not
        # N distinct named approvers; honouring it would admit the crossing with
        # no votes at all and leave the question it gated unanswered in the
        # durable graph. `_multi_party_rules` is the single predicate every
        # admission path consults.
        #
        # The refusal has exactly ONE exception, and it is not an operator
        # request: `decision` is the satisfied decision for the multi-party
        # `kind='lease'` ticket whose acquisition this session is retrying, and
        # `_decision_authorizes_grant` re-derives that proof from the live
        # ledger and the decision graph before letting the mint through. Without
        # it, an `effect lease` under a multi-party rule could never be acquired
        # at all — the votes would have no consumable answer — so the exception
        # is what re-admits the lease WITHOUT widening the rule: the authority
        # is still the N votes, and the grant it produces is lease-tagged, so
        # `_find_standing_grant` still refuses it at every class-(c) crossing.
        rules = self._multi_party_rules({"capabilities": shape_caps})
        if rules and not self._decision_authorizes_grant(decision, ticket_hash):
            raise SessionError(
                f"cannot mint a standing grant for `{component}`: the approval "
                f"rule covering this crossing demands {rules[0].quorum_text()}, "
                f"and a multi-party rule is answered by votes, never by a "
                f"standing grant (roadmap item 471, separation of duties). A "
                f"standing grant is one operator's authority recorded once, so "
                f"it would admit the crossing with zero votes. Cast a vote "
                f"instead with `revl_approve(hash=…, vote=…, asToken=…)`, then "
                f"re-issue the refused crossing: the satisfied decision IS its "
                f"approval, spent single-use there. That is also the only route "
                f"a quorum-gated `effect lease` has — re-run the load that "
                f"raised the lease ticket and its grant is minted from the "
                f"satisfied decision itself, once the votes are in")

        # issue #1982: the refusal item 246's per-call floor was missing. A
        # `capability <glob> may never be granted standing` clause marks a
        # capability one operator yes may never be WIDENED over, and the mint is
        # refused HERE, at the source, for BOTH ways of naming what is granted —
        # exactly as the item-471 block above, and for the same reason: a
        # standing grant that cannot be minted can never be matched by a later
        # crossing. The capability stays USABLE: the crossing still prompts and
        # `revl_approve(hash=…)` still answers it one call at a time. Checked
        # over the granted spelling AND the ticket's capability fold, so a
        # resource-scoped spelling is caught by a bare-token clause.
        never = self._never_standing_rules(
            {"capabilities": list(shape_caps)
             + ([capability] if capability is not None else [])})
        if never:
            cap, rule = never[0]
            raise SessionError(
                f"cannot mint a standing grant for `{component}`: the bound "
                f"policy marks `{cap}` never-standing "
                f"(`{rule.to_dsl()}`, issue #1982), so one operator `yes` may "
                f"never be widened into a standing grant for it — not with "
                f"`uses`, not with a TTL, and not from an outstanding ticket. "
                f"The capability is still usable: re-issue the crossing and "
                f"approve THAT call with `revl_approve(hash=…)`, one call at a "
                f"time. To make the standing shape legal, remove or narrow the "
                f"clause in the boundary policy.")

        # item 416c: a resource dimension declared `Secret[T]` binds to the
        # REDACTED placeholder (approval.bind_resource_scope), never the real
        # value — an operator can never have SEEN the value to scope a grant to
        # it. Every secret-valued crossing of that operation binds to the SAME
        # placeholder token, so a grant minted against it would cover every
        # future crossing regardless of the (different) real value each one
        # actually carries — the exact over-authorization a resource-scoped
        # grant exists to prevent. Refused rather than silently widened; the
        # crossing keeps prompting single-use.
        if capability is not None and REDACTED_SECRET in capability:
            raise SessionError(
                f"capability {capability!r} scopes a `Secret[T]` resource "
                f"parameter — its value is never shown, so it cannot be named "
                f"in a standing grant (item 416c: this would silently widen "
                f"one approval to cover every future secret value at this "
                f"position). Approve each crossing individually with "
                f"`revl_approve(hash=...)` instead.")

        # item 294 Slice 2: erase a ceiling parameter (`calls=N`) from the
        # grant's stored valuation and translate it into the shipped
        # `remainingUses` counter. A CROSSING binds no `calls` (one call is one
        # call), so a grant that kept `calls=N` in its cone would cover no
        # crossing ever; the ceiling governs the mint, not per-crossing matching.
        # The coverage checks above ran on the FULL spelling (ceiling included in
        # the mint-vs-declaration bound), so erasure happens only now, for
        # storage. `calls` sets `remainingUses` (the tighter of it and any
        # explicit `uses`); other ceiling kinds (`size`) are dropped from the
        # cone with no counter — revl does not meter bytes (scoped to a later
        # item), so an unmetered ceiling leaves boundedness to `uses`/`ttl`.
        #
        # item 470 stage 1: erasure is a storage decision, not a decision to
        # FORGET. What the operator stated is kept verbatim on the entry
        # (`declaredCeilings`) so the grant stays a DECLARATION the gate can
        # compare a crossing against later. Without it the two predicates keyed
        # to the grant had nothing left of the ceiling to read: the find path
        # admitted a crossing declaring any budget at all, and the revoke path
        # could not match the very spelling the grant was minted with.
        # issue #1062: the spelling the operator STATED, kept before the
        # erasure below so the mint can be compared against what the profile
        # declares this operator may mint. The erased form is a storage
        # decision, and comparing a declaration against a storage form is how
        # the gate's own two predicates failed open in the first place.
        stated_capability = capability
        declared_ceilings: dict = {}
        try:
            minted_cap = cap_order.parse_cap(capability)
        except cap_order.CapError:
            minted_cap = None
        if minted_cap is not None and not minted_cap.is_bare():
            resource_cap, ceilings = cap_order.split_ceilings(minted_cap)
            calls = ceilings.get("calls")
            if calls is not None:
                uses = calls if uses is None else min(uses, calls)
            if ceilings:
                capability = resource_cap.to_str()
                declared_ceilings = dict(ceilings)

        effective_ttl = ttl_ms if ttl_ms is not None else policy_ttl
        if uses is None and effective_ttl is None:
            raise SessionError(
                "a standing grant must be bounded — give `uses`, `ttlMs`, or "
                "load a policy with a `requires approval ttl` rule for this "
                "capability. An unbounded standing grant is refused (item 344 "
                "keeps consent bounded)")

        # issue #1062 / item 470 stage 3: the mint is itself a refinement of
        # what the operator's profile DECLARES it may mint. Item 470 stage 1
        # made the class-(c) gate refine a crossing against what a grant
        # declared; until this line the grant was minted unchecked, so the
        # authority was bounded downstream and unbounded upstream — `approve`
        # alone implied minting over any capability, with any ceiling, for any
        # number of uses.
        #
        # Enforced HERE rather than in `operator.decide`, deliberately. This is
        # the ONE implementation behind every route to a standing grant (the
        # public verb, a proactive capability mint, and the item-471 lease
        # bridge), and it is the first point at which the three things being
        # bounded are resolved: a mint from an outstanding ticket names no
        # capability in its arguments, `uses` may come from a `calls=N` in the
        # spelling or from a lease ticket, and the window may come from a policy
        # `requires approval ttl` rule. A check at `decide` would see the raw
        # arguments only, so it would be a partial one an operator could route
        # around by minting from a ticket, and two enforcement points that can
        # disagree are worse than one that cannot.
        mint_refusal = _operator.mint_refusal(
            getattr(self, "operator", None), capability=stated_capability,
            uses=uses, ttl_ms=effective_ttl)
        if mint_refusal is not None:
            raise SessionError(mint_refusal)

        now = self._now_ms()
        request_id = ("grant:" + str(len(self._grants) + 1) + ":" + capability)
        entry = {
            "requestId": request_id,
            "kind": "standing-grant",
            "capability": capability,
            "candidateHash": candidate_hash,
            "component": component,
            "session": self._session_id,   # invariant 5: session-bound
            "grantedAt": now,
            "expiresAt": (now + effective_ttl) if effective_ttl is not None
            else None,
            "remainingUses": uses,          # None = bounded only by TTL/session
            "consumed": False,
            "revoked": False,               # item 379: set by an early revoke
            "lease": is_lease,              # item 294: minted from an effect lease
            # item 442 (issue #2693): the delegation record. `subject` is the
            # party the authority was LENT to (None until a delegated use names
            # one) and `chain` is who lent what to whom, shaped for depth from
            # day one even though v1 writes exactly one link. `component` above
            # stays the CROSSING component the ticket bound; the LENDER (the
            # component that acquired the lease and handed it out) is written to
            # `lender` at the first delegated use, because those can differ and
            # the design's row names the delegator. A delegation SHARES
            # authority, it never transfers it, so the delegatee holds nothing
            # once the call returns.
            "subject": None,
            "chain": [],
            # item 470 stage 1: the ceilings the mint spelling STATED, kept after
            # the erasure above so the grant is still a declaration at the
            # crossing. `calls` is here for the audit and is not re-compared
            # (`_METERED_CEILINGS`): `remainingUses` above already meters it.
            "declaredCeilings": declared_ceilings,
        }
        self._grants.append(entry)
        tk = self._tickets.get(ticket_hash) if ticket_hash else None
        dist = (self._distillation_ledger_fields(tk) if tk is not None
                else {"operator": self._operator_token()})
        granted = {
            "requestId": entry["requestId"], "kind": entry["kind"],
            "capability": entry["capability"],
            "candidateHash": entry["candidateHash"],
            "component": entry["component"], "session": entry["session"],
            "expiresAt": entry["expiresAt"],
            "remainingUses": entry["remainingUses"], **dist}
        wal = self._approval_wal()
        if wal is not None:
            wal.record_approval_granted(granted)
        self._approval_records.append({"record": "approval-granted", **granted})
        return {"granted": True, "kind": "standing-grant",
                "requestId": entry["requestId"], "capability": capability,
                "component": component, "candidateHash": candidate_hash,
                "remainingUses": uses, "expiresAt": entry["expiresAt"]}

    def revoke_standing_grant(self, *, capability: str | None = None,
                              request_id: str | None = None) -> dict:
        """Retire a SESSION-SCOPED STANDING GRANT EARLY (roadmap item 379).

        The symmetric partner of `mint_standing_grant` (item 344). A grant lapses
        on its own at its TTL, when its uses run out, or at session end; this is
        the only way to retire one BEFORE any of those, effective immediately and
        mid-session. Once revoked, the next class-(c) crossing the grant WOULD
        have covered prompts again (fail-closed) — the grant no longer
        auto-approves anything.

        Targeted by the SAME key `revl_approve` mints against, so revoke composes
        with a token-keyed (item 343) grant exactly as mint does:

          * a CAPABILITY (the default, capability-keyed shape) revokes EVERY live
            standing grant for that capability in this session — the token
            `emission[gateway.send]` declares when scoped (item 343), the extern
            name otherwise. This mirrors `mint_standing_grant(capability=...)`,
            which is also capability-keyed;
          * a `request_id` (the id `mint_standing_grant` returns) revokes exactly
            the one grant it names — the precise shape for retiring one of several
            grants held for the same capability.

        Revoking a capability (or id) with no LIVE grant is a clean no-op: a typed
        `{"revoked": True, "count": 0, ...}`, never a crash — idempotent, so a
        double-revoke or a stale id is harmless. Each retired grant is marked
        `revoked` (and `consumed`, so `_find_standing_grant` skips it with no new
        branch on the hot path) and gets a durable `approval-revoked` WAL record,
        so the audit can tell an operator's early cut from a natural lapse.

        Gated (in the mcp verb dispatch) by the `approve` operator verb, exactly
        as `revl_approve` — deciding to withdraw consent is the same authority as
        granting it."""
        if capability is None and request_id is None:
            raise SessionError(
                "provide a `capability` to revoke every standing grant for it, "
                "or a `requestId` (the id the mint returned) to revoke one "
                "specific grant (item 379)")

        # item 379 / revocation-F5b: a capability-wide revoke must carry the SAME
        # ambiguity refusal a proactive `mint_standing_grant(capability=...)` has.
        # A capability reachable via more than one distinct closure (component)
        # is ungated at the operator layer — `_approve_targets` cannot scope it to
        # one crossing component, so it defers (None) and `decide` lets it through
        # on the assumption the handler refuses. That is true for mint but was
        # FALSE for revoke, so a subject-scoped operator (e.g. `may approve on
        # payments`) could revoke grants on components outside its scope. Refuse
        # the ambiguous capability-wide revoke here, exactly as mint does; retiring
        # one grant of an ambiguous capability is still available by `requestId`.
        if capability is not None and self._class_map is not None:
            targets = self._class_map.crossings_for_capability(capability)
            comps = sorted({t["component"] for t in targets})
            if len(comps) > 1:
                raise SessionError(
                    f"capability {capability!r} is reachable via {len(comps)} "
                    f"distinct closures (components {', '.join(comps)}) — a "
                    f"capability-wide revoke would cross operator scopes. Revoke "
                    f"one grant by `requestId` (the id the mint returned), exactly "
                    f"as an ambiguous proactive mint is refused (item 379)")

        revoked_ids: list[str] = []
        for g in self._grants:
            if g.get("revoked") or g["consumed"]:
                continue                     # already retired or spent to zero
            if g["session"] != self._session_id:
                continue                     # invariant 5: this session's grants
            if request_id is not None and g["requestId"] != request_id:
                continue
            if capability is not None and not self._grant_within(g, capability):
                continue                     # retire the revoke spelling's whole sub-cone
            g["revoked"] = True
            g["consumed"] = True             # so _find_standing_grant skips it
            revoked_ids.append(g["requestId"])
            wal = self._approval_wal()
            if wal is not None:
                wal.record_approval_revoked(g["requestId"])

        out = {"revoked": True, "count": len(revoked_ids),
               "requestIds": revoked_ids}
        if capability is not None:
            out["capability"] = capability
        if request_id is not None:
            out["requestId"] = request_id
        return out

    # -- item 251 Slice 2: the distillation operator surface ----------------

    def distillation_offers(self) -> dict:
        """Fold this session's approval ledger to candidate `AutoApproveRule`
        offers (roadmap item 251, §4). Read-only and PROPOSE-ONLY: it applies no
        policy. Scoped to the CALLER's own grants - an operator sees offers
        distilled only from yeses attributed to them (an empty operator token sees
        the unattributed grants, the ungated single-agent case). Each offer carries
        its rule text, blast radius, attributed operator, and source sessions."""
        from ..distill import distill  # noqa: PLC0415 - pure, lazy
        me = self._operator_token()
        records = [r for r in self._approval_records
                   if str(r.get("operator", "")) == me]
        result = distill(records)
        offers = []
        never_refusals = []
        for off in result.offers:
            # issue #1982: a distilled rule is STANDING auto-approval, so the
            # policy's never-standing clause refuses it exactly as it refuses a
            # mint. Filtered HERE, at the offer, so the operator is never invited
            # to review a rule the apply gate would then refuse; the refusal is
            # reported in the same shape as `distill`'s own, with `never-standing`
            # as the reason.
            blocked = self._rule_never_standing(off.rule)
            if blocked:
                cap, rule_ns = blocked[0]
                never_refusals.append({
                    "reason": "never-standing", "token": cap, "realm": "",
                    "detail": f"the bound policy marks `{cap}` never-standing "
                              f"(`{rule_ns.to_dsl()}`, issue #1982), so the rule "
                              f"`{off.rule_text}` may not be applied - it would "
                              f"stand for unbounded crossings of `{cap}`. The "
                              f"capability is still usable: keep approving each "
                              f"crossing per call"})
                continue
            offers.append({
                "offerId": "offer:" + hashlib.sha256(
                    off.rule_text.encode("utf-8")).hexdigest()[:16],
                "rule": off.rule_text,
                "operator": off.operator,
                "sessions": list(off.sessions),
                "grantCount": off.grant_count,
                "blast": {
                    "covered": off.blast.covered,
                    "total": off.blast.total,
                    "resourceScope": off.blast.resource_scope,
                    "destinations": list(off.blast.destinations),
                    "negativeGuarantee": sorted(off.blast.negative_guarantee),
                }})
        refusals = [{"reason": r.reason.value, "token": r.token,
                     "realm": r.realm, "detail": r.detail} for r in result.refusals]
        return {"offers": offers, "refusals": refusals + never_refusals}

    def _rule_never_standing(self, rule) -> list:
        """`_never_standing_rules` over a distilled rule's own canonical capability
        spellings (item 251) - the offer/apply half of the issue-#1982 predicate,
        so the two standing paths answer to the one clause through one function.
        `distillation_offers` filters on it and `apply_distillation` REFUSES on
        it (the hard gate: an offer id can outlive the policy that produced it,
        and `_offer_by_id` re-folds the ledger, so both ends must check)."""
        return self._never_standing_rules(
            {"capabilities": list(getattr(rule, "caps", ()) or ())})

    def _offer_by_id(self, offer_id: str):
        """Resolve an offer id back to its `DistilledOffer` (re-folding the ledger,
        so the applied rule is exactly the reviewed text - never operator-supplied
        rule text that the review never saw)."""
        from ..distill import distill  # noqa: PLC0415
        me = self._operator_token()
        records = [r for r in self._approval_records
                   if str(r.get("operator", "")) == me]
        for off in distill(records).offers:
            oid = "offer:" + hashlib.sha256(
                off.rule_text.encode("utf-8")).hexdigest()[:16]
            if oid == offer_id:
                return off
        return None

    def apply_distillation(self, offer_id: str) -> dict:
        """Install a distilled offer as a live `AutoApproveRule` (roadmap item 251,
        §4). Writes the rule into the bound policy (`self.sandbox`), re-materializes
        it against the live generation (binding the H1 reviewed component set to
        the offer's blast set), and records a `distillation-applied` WAL fact with
        the attribution (`distilledBy`, `reviewedBy`, `appliedAt`, the ledger
        window). Gated in the mcp verb dispatch by the item-55 `approve` verb - the
        same authority as granting the underlying yeses.

        Carries the mint/revoke ambiguity refusal: a distilled cone whose rule text
        already stands in the policy is refused rather than silently duplicated."""
        import dataclasses  # noqa: PLC0415 - stdlib
        from ..policy import Policy  # noqa: PLC0415
        offer = self._offer_by_id(offer_id)
        if offer is None:
            raise SessionError(
                f"unknown distillation offer {offer_id!r} - re-read "
                f"`distillation_offers` (the ledger folds to the current offers; "
                f"an offer id is stable only while its shape is still settled)")
        rule = offer.rule
        pol = self.sandbox if self.sandbox is not None else Policy()
        existing = {r.to_dsl() for r in getattr(pol, "auto_approve_rules", ())}
        if rule.to_dsl() in existing:
            raise SessionError(
                f"a rule with the identical text is already applied "
                f"({rule.to_dsl()!r}) - an offer already covered by a live rule is "
                f"refused rather than duplicated (item 251, the apply ambiguity "
                f"refusal)")
        # issue #2551: a distilled rule is STANDING auto-approval, the same yes as
        # a standing grant installed by a different verb, so the separation check
        # has to answer here too or this route is the way around it - exactly the
        # reason the #1982 and #1062 checks just below also live here rather than
        # only at the mint. The applier is not answering a ticket another identity
        # raised: there is no ticket, and `offer.operator` names whose yeses were
        # distilled, so `None` is the right argument - the proactive branch of
        # `_refuse_self_grant`, the same one `revl_approve(capability=...)` takes.
        # Placed after only the duplicate-text refusal, which is not a property of
        # identity, and before both refusals about the rule's own shape:
        # unconditional, it gates every mutation and cannot be reached past.
        self._refuse_self_grant(None)
        # issue #1982: the hard gate, and the reason the check lives HERE as well
        # as at the offer. A distilled rule is STANDING auto-approval reached by a
        # different verb than the mint, so a never-standing clause enforced only on
        # `revl_approve(capability=…)` would leave this as the way around it; and
        # an offer id carried from before the clause was bound must not install
        # now. Refused fail-closed - a capability the predicate cannot resolve is
        # not read as allowed - and BEFORE any policy mutation.
        blocked = self._rule_never_standing(rule)
        if blocked:
            cap, rule_ns = blocked[0]
            raise SessionError(
                f"cannot apply distillation {offer_id}: the bound policy marks "
                f"`{cap}` never-standing (`{rule_ns.to_dsl()}`, issue #1982), so "
                f"one operator `yes` may never be widened into a standing "
                f"auto-approve rule for it. The capability is still usable: the "
                f"crossing still prompts and `revl_approve(hash=…)` still "
                f"approves THAT call. To make the standing shape legal, remove "
                f"or narrow the clause in the boundary policy.")
        # issue #1062: a distilled rule is standing auto-approval too, so the
        # same declaration bounds it. Without this the `may mint` line would
        # bound only one of the two ways an operator holding `approve` installs
        # a standing yes, and the other would be the way around it. Each of the
        # rule's capability spellings is checked against the profile, with the
        # rule's own `uses`/`ttl` as the two numeric axes — a rule that bounds
        # neither is an unbounded standing yes and refuses against any stated
        # bound, which is the fail-closed direction. The rule's COMPONENT GLOB,
        # its realm and its admitted taint set are not dimensions a `may mint`
        # line states, so they are bounded by the `approve` verb's own subject
        # scoping (`operator._distillation_targets`) exactly as before.
        for cap in rule.caps:
            refusal = _operator.mint_refusal(
                getattr(self, "operator", None), capability=cap,
                uses=rule.uses, ttl_ms=rule.ttl_ms)
            if refusal is not None:
                raise SessionError(
                    f"{refusal}\n  a distilled rule installs a STANDING "
                    f"auto-approve, which is the same authority as minting a "
                    f"standing grant, so it answers to the same `may mint` "
                    f"declaration (item 251 applies, issue #1062 bounds it)")
        self.sandbox = dataclasses.replace(
            pol, auto_approve_rules=tuple(pol.auto_approve_rules) + (rule,))
        # bind the H1 reviewed set to the offer's blast components (the enumerated
        # set the operator reviewed), not merely the current glob membership.
        reviewed = frozenset(nc.component for nc in offer.blast.not_covered) \
            | self._glob_members(rule.component)
        self._auto_reviewed[rule.to_dsl()] = reviewed
        # a freshly applied rule is a fresh operator review, so it starts with its
        # own budget: drop any spend left behind by a previous apply/revoke cycle
        # of the identical rule text (a re-applied rule is re-reviewed, not
        # re-armed from a stale counter).
        self._auto_spend.pop(rule.to_dsl(), None)
        self._install_auto_approve_rules()
        now = self._now_ms()
        me = self._operator_token()
        fields = {
            "rule": rule.to_dsl(),
            "distilledBy": offer.operator,
            "reviewedBy": me,
            "distilledFrom": {"sessions": list(offer.sessions),
                              "grantCount": offer.grant_count},
            "blast": {"covered": offer.blast.covered, "total": offer.blast.total},
            "appliedAt": now,
        }
        wal = self._approval_wal()
        if wal is not None:
            wal.record_distillation_applied(fields)
        self._distillation_seq += 1
        return {"applied": True, "offerId": offer_id, "rule": rule.to_dsl(),
                "distilledBy": offer.operator, "reviewedBy": me}

    def revoke_distillation(self, rule: str) -> dict:
        """Retire an applied distilled rule from the live policy (roadmap item 251,
        §4), the symmetric partner of `apply_distillation`. Removes the rule
        (matched by its canonical DSL text), re-materializes, and records a
        `distillation-revoked` WAL fact - the NEXT matching crossing prompts again
        (fail-closed); consume-before-fire already covers any in-flight crossing.
        Revoking a rule with no live match is a clean no-op (`count: 0`). Gated by
        the item-55 `approve` verb, exactly as apply."""
        import dataclasses  # noqa: PLC0415
        pol = self.sandbox
        rules = tuple(getattr(pol, "auto_approve_rules", ())) if pol is not None \
            else ()
        # canonicalize the target through the parser so a caller can name the rule
        # by any equivalent spelling; fall back to the raw text on a parse miss.
        want_dsl = {rule}
        try:
            from ..policy import parse_policy  # noqa: PLC0415
            want_dsl |= {r.to_dsl() for r in parse_policy(rule).auto_approve_rules}
        except Exception:  # noqa: BLE001 - a bare id or non-DSL fragment
            pass
        kept, removed = [], []
        for r in rules:
            if r.to_dsl() in want_dsl:
                removed.append(r.to_dsl())
            else:
                kept.append(r)
        if removed and pol is not None:
            self.sandbox = dataclasses.replace(pol,
                                               auto_approve_rules=tuple(kept))
            # a revoked rule's budget is spent authority with no rule to hold it;
            # drop it so a later re-apply of the same text starts clean.
            for dsl in removed:
                self._auto_spend.pop(dsl, None)
            self._install_auto_approve_rules()
            me = self._operator_token()
            wal = self._approval_wal()
            for dsl in removed:
                if wal is not None:
                    wal.record_distillation_revoked({"rule": dsl, "revokedBy": me})
            self._distillation_seq += 1
        return {"revoked": True, "count": len(removed), "rules": removed}

    # -- item 251 Slice 3: the time axis over the persisted ledger -----------

    # a "prompt" in the series is a human decision the ledger recorded: a yes
    # (`approval-granted`) or a no (`approval-denied`). A crossing a standing
    # grant or a distilled rule auto-approved writes neither, so it never counts
    # here - which is exactly why the series falls as distillation lands.
    _PROMPT_RECORDS = ("approval-granted", "approval-denied")

    def _prompts_per_session_series(self, records: list) -> list:
        """The persisted per-session prompt tally (§4, the time axis): one entry
        per session that raised at least one class-(c) approval prompt, in the
        order the sessions FIRST appear in the WAL. The WAL is append-ordered and
        fsync'd per record, so first-appearance order is a stable wall-clock
        ordering with no timestamp tie to break - deterministic across reads.

        Distillation is what bends the series down: a crossing a distilled rule
        now auto-approves stops writing an `approval-granted`, so that session's
        count trends toward the irreducible floor instead of resetting each
        session (the item-248 headline made measurable over time)."""
        order: list = []
        counts: dict = {}
        for rec in records:
            if rec.get("record") not in self._PROMPT_RECORDS:
                continue
            sid = str(rec.get("session", ""))
            if sid not in counts:
                counts[sid] = 0
                order.append(sid)
            counts[sid] += 1
        return [{"session": sid, "prompts": counts[sid]} for sid in order]

    def _distillation_impact(self, records: list) -> dict:
        """The before/after prompt reduction each applied rule achieved, plus the
        irreducible floor (§4). Both are computed from the SAME WAL the series
        reads and the SAME predicates the runtime consent path enforces:

          * `perRule`: one entry per `distillation-applied` record, in ledger
            order. `before` is the count of recorded prompts of the rule's shape
            that fell BEFORE the apply point, `after` the count that fell after -
            using `distill.blast_radius`, the runtime coverage predicate, so a
            prompt counts iff the rule would have covered it. A settled rule drives
            `after` to zero: the matching crossings now auto-approve and write no
            prompt, so `reduced = before - after` is the prompts the rule removed.
          * `floor`: the count of distinct shape keys the distiller CANNOT distill
            (seen in one session, mixed-operator, taint-varying, or spanning
            resource values with no common cone) - the irreducible count of
            genuinely novel decisions the series converges on, not a rhetorical
            target."""
        from ..distill import blast_radius, distill  # noqa: PLC0415 — pure, lazy
        from ..policy import parse_policy  # noqa: PLC0415
        # keep each prompt's WAL POSITION, not the dict, so two shape-identical
        # prompts never collide the way `list.index` (value equality) would.
        prompts = [(i, r) for i, r in enumerate(records)
                   if r.get("record") in self._PROMPT_RECORDS]
        per_rule: list = []
        for idx, rec in enumerate(records):
            if rec.get("record") != "distillation-applied":
                continue
            text = str(rec.get("rule", ""))
            try:
                rules = parse_policy(text).auto_approve_rules
            except Exception:  # noqa: BLE001 — a malformed record is not a metric
                continue
            if not rules:
                continue
            rule = rules[0]
            before_win = [r for pos, r in prompts if pos < idx]
            after_win = [r for pos, r in prompts if pos > idx]
            before = blast_radius(rule, before_win).covered
            after = blast_radius(rule, after_win).covered
            per_rule.append({
                "rule": rule.to_dsl(),
                "before": before,
                "after": after,
                "reduced": before - after,
                "appliedAt": rec.get("appliedAt"),
            })
        floor = len(distill(records).refusals)
        return {"floor": floor, "perRule": per_rule}

    def approval_metrics(self) -> dict | None:
        """The auto-approve headline numbers for `session.state()` (Decision 6):
        the posture tally, percent auto-approved-with-proof, prompts-per-session,
        and the outstanding class-(c) tickets. None when no policy is configured,
        so `state()` stays byte-identical off-policy."""
        if self.approval_policy is None:
            return None
        owner = self._owner
        approvals = dict(owner.approvals) if owner is not None \
            else {"silent": 0, "atCommit": 0, "prompted": 0}
        prompts = dict(owner.prompts) if owner is not None else {}
        percent = owner.percent_auto_approved() if owner is not None else None
        # item 251 Slice 3: the persisted time axis, folded from the WAL (which
        # outlives the session) rather than the in-memory single-session ledger.
        ledger = self._wal_ledger_records()
        return {
            "policy": self.approval_policy,
            "approvals": approvals,
            "percentAutoApproved": percent,
            "promptsPerSession": sum(prompts.values()) if prompts else 0,
            "prompts": prompts,
            "outstandingTickets": sorted(self._tickets),
            # item 344: the grant-consumed half of the picture — per-call
            # class-(c) crossings that auto-approved against a standing grant
            # instead of prompting, and the grants currently live. This is what
            # takes prompts-per-session below the single-use floor for a
            # repeat-shaped session.
            "grantsConsumed": self._grants_consumed,
            # item 310: seam-method cache hits in their OWN counter, never folded
            # into `silent` (which would overstate the auto-approved-with-proof
            # number). A hit is a prompt avoided by proof of FRESHNESS, not of
            # revertibility — its own line (design laundering point 5).
            "cacheHits": self._cache_hits,
            "standingGrants": [
                {"capability": g["capability"], "component": g["component"],
                 "remainingUses": g.get("remainingUses"),
                 "expiresAt": g.get("expiresAt"), "consumed": g["consumed"],
                 # item 379: True when an operator retired the grant EARLY (as
                 # opposed to it lapsing on uses/TTL). Both leave it out of the
                 # live set; this bit distinguishes them for the audit.
                 # item 442: a delegation whose lender lapsed or was swapped is
                 # also marked here at the delegated crossing that discovers it,
                 # so the row an operator reads says the handle is retired.
                 "revoked": g.get("revoked", False),
                 # item 442 (issue #2693): the delegation record an operator
                 # reads. `lender` is the component that acquired and handed out
                 # the lease (which can differ from `component`, the crossing
                 # component the grant is bound to), `subject` is the party the
                 # authority was lent to, and `chain` is who lent what to whom.
                 # They are None/[] until a delegated use names a subject, so an
                 # ordinary lease's row is unchanged in meaning.
                 "lender": g.get("lender"),
                 "subject": g.get("subject"),
                 "chain": [dict(link) for link in (g.get("chain") or [])]}
                for g in self._grants],
            # item 251 Slice 3: the TIME AXIS. `promptsPerSessionSeries` is the
            # per-session prompt tally read from the WAL (deterministic, ordered by
            # first appearance), and `distillationImpact` carries the before/after
            # prompt reduction each applied rule achieved plus the irreducible
            # floor (§4). Both fold the persisted ledger, so prompts-per-session
            # trends toward the floor ACROSS sessions instead of resetting.
            "promptsPerSessionSeries": self._prompts_per_session_series(ledger),
            "distillationImpact": self._distillation_impact(ledger),
        }

    # -- backwards replay (docs/replay.md) ---------------------------------

    def _timeline(self, component: str | None):
        if self.recorder is None:
            raise SessionError(
                "this composition was not loaded with recording on — call "
                "revl_load with `record: true` (recording has to be installed "
                "before activation, so it cannot be turned on retroactively)")
        replay = replay_module()
        try:
            return self.recorder.timeline(component)
        except replay.ReplayError as error:
            raise SessionError(str(error)) from None

    def timeline(self, component: str | None = None) -> dict:
        """The recorded accumulator: every effect step in order, its inverse,
        and every emission — marked as the one thing that has none."""
        if self.recorder is None:
            raise SessionError(
                "this composition was not loaded with recording on — call "
                "revl_load with `record: true`")
        if component is None:
            return self.recorder.as_dict()
        return self._timeline(component).as_dict()

    def inspect_step(self, component: str | None, at: int) -> dict:
        return self._timeline(component).inspect(at)

    def bisect(self, component: str | None, predicate: str) -> dict:
        """Binary-search the recorded timeline for the first step at which
        `predicate` flips — git-bisect for an execution. Read-only: the
        predicate is evaluated over the `inspect` reconstruction of each probed
        step, so the timeline is never mutated and the answer is reached in
        log2(N) evaluations. The report carries the found step's full record and
        the verified/unverified status of the effects on the path to it."""
        replay = replay_module()
        timeline = self._timeline(component)
        try:
            return timeline.bisect(predicate)
        except replay.ReplayError as error:
            raise SessionError(str(error)) from None

    def step_back(self, component: str | None, to: int,
                  force: bool = False) -> dict:
        """Unwind the accumulator to step `to`, leaving the component LIVE.

        This is not a teardown: no fiber is disposed, the provisions that
        survive stay callable, and the composition can be inspected and
        stepped forward again.
        """
        replay = replay_module()
        timeline = self._timeline(component)
        try:
            report = self._run(timeline.step_back(to, force=force))
        except replay.IrreversibleStep as error:
            raise SessionError(str(error)) from None
        except replay.ReplayError as error:
            raise SessionError(str(error)) from None
        if self._driver is not None:
            self._run(self._driver._flush())
            report["trace"] = self._driver.drain_events()
            report["providedKeys"] = sorted(self._driver.resolved_keys())
        return report

    def replay_forward(self, component: str | None, frm: int) -> dict:
        """Re-run the tail after step `frm` by re-invoking the calls that
        produced it. Activation-body steps are reported as not replayable
        rather than faked — see docs/replay.md."""
        timeline = self._timeline(component)
        plan = timeline.forward_plan(frm)
        replayed = []
        for item in plan["replay"]:
            if item.get("kind") != "call":
                # a REPL-origin step (`revl run --record`); the session has no
                # REPL to re-evaluate it in, so it is reported, not guessed at
                replayed.append({**item, "error": "not replayable from a session "
                                                  "— this step came from a REPL line"})
                continue
            outcome = {"key": item["key"], "method": item["method"],
                       "args": item["args"]}
            try:
                outcome["result"] = self.call(item["key"], item["method"],
                                              item["args"])["result"]
            except ApprovalRequired as exc:
                # item 246, exit test 13: a replayed class-(c) crossing is refused
                # at the same chokepoint a fresh call hits (the decision lives in
                # `Session.call`, which `replay_forward` re-invokes), so the ticket
                # surfaces here too — the replay is not a bypass.
                outcome["approvalRequired"] = True
                outcome["ticket"] = exc.ticket
            except Exception as exc:  # noqa: BLE001 — a failed replay is a result
                outcome["error"] = f"{type(exc).__name__}: {exc}"
            replayed.append(outcome)
        return {**plan, "replayed": replayed}

    # -- two-phase-admission Slice 0: the surface epoch + content digests -----
    # (design 460 §3). COMPUTED here; nothing yet DRIVES recovery off them — the
    # decision record, the stage records and forward recovery are Slices 1-3.

    def _base_manifest_hash(self) -> str | None:
        """The content digest of the LIVE composition manifest — the across-restart
        half of the surface CAS key (design 460 §3). Recomputed from `self.ir`, so
        a restart derives it from the restored base rather than trusting a recorded
        value. Same canonical shape as the commit gate's `_hash_manifest` (sorted
        keys, no whitespace variance, `sha256:` prefix) so the two hashes read the
        same on the WAL. None when nothing is loaded."""
        return _base_manifest_hash_of(self.ir)

    def _class_map_digest(self, class_map=None) -> str | None:
        """The content digest of the class map over the live composition (design
        460 §3): the per-(key, realm) provider assignments AND the per-scope class,
        sorted and hashed. The load-bearing half — a base whose manifest matches
        but whose policy reclassified a granted provider's crossing is a surface a
        decision never saw, and this digest moves where `baseManifestHash` would
        not. Recomputed, never trusted from a record. None when the policy is off
        (no class map). Pass `class_map` to digest a map other than the live one
        (e.g. the merged map a not-yet-wired turn builds)."""
        return _class_map_digest_of(self._class_map if class_map is None
                                    else class_map)

    def _forward_surface_for_turn(self, bundle: dict) -> dict:
        """Recompute the surface a recorded turn's decision was taken against, from
        the RESTORED base plus the recorded turn source (design 460 §3, forward
        recovery's content CAS). Returns `{baseManifestHash, classMapDigest}` where
        `baseManifestHash` is the restored base's manifest and `classMapDigest` is
        the digest of the class map over the MERGED (base + turn) composition — the
        two halves an `admit-decided` record's `expected` block carries.

        The turn is recompiled under the item-329 untrusted-author profile and
        merged into the live base exactly as `_wire_turn` would, but nothing is
        plugged: this is a pure re-derivation of the surface, never trusted from
        the record. Raises `SessionError` if the recorded turn no longer compiles
        against the restored base (a checker that now refuses it) — forward
        recovery reads that as a turn it must not resume, exactly as `restore`
        refuses a base the current checker rejects (§2.1)."""
        from ..admit_profile import AdmissionProfile  # noqa: PLC0415
        from ..compiler import compile_source  # noqa: PLC0415
        from ..errors import RevlError  # noqa: PLC0415
        sources = bundle.get("sources") or {}
        granted = bundle.get("granted") or ()
        modules = bundle.get("modules") or {}
        # one file per the admit bundle (a per-turn source is a single unit).
        filename, source = next(iter(sources.items()))
        profile = AdmissionProfile.untrusted_author(granted)
        try:
            turn_doc = compile_source(source, filename, manifest=self.ir,
                                      modules=modules, profile=profile)
        except RevlError as error:
            raise SessionError(
                f"the recorded turn no longer compiles against the restored base "
                f"({error}); forward recovery does not resume it on stale "
                f"authority (design 460 §2.1)",
                plain=getattr(error, "plain", None)) from None
        merged = self._merged_turn_ir(turn_doc)
        return {"baseManifestHash": self._base_manifest_hash(),
                "classMapDigest": self._class_map_digest(
                    class_map=self._build_class_map(merged))}

    # -- design 460 §4: the journal-served plug seam ------------------------ #

    def begin_journal_served(self, decision_id: str, served: dict) -> None:
        """Enter journal-served mode for a forward re-apply of `decision_id`
        (design 460 §4). `served` maps this decision's fenced-crossing ordinals to
        the outcomes the journal recorded on completion; while the mode is open,
        `serve_fenced_crossing` returns a recorded outcome for a completed fenced
        crossing rather than letting it dispatch. Forward recovery
        (`recover_forward_admissions`) opens this around the re-plug of an
        ADVANCED decision whose fenced crossings all completed, so a fresh process
        re-materializes the turn's provisions without re-running a fenced extern.
        Resets the seam position and the dispatch witness."""
        self._journal_served = dict(served)
        self._journal_served_decision = decision_id
        self._journal_served_ordinal = 0
        self._fenced_dispatch_count = 0

    def end_journal_served(self) -> None:
        """Leave journal-served mode (design 460 §4). Idempotent, so a re-apply's
        `finally` can call it unconditionally. Leaves `_fenced_dispatch_count`
        intact for the caller to read the seam's verdict (zero == everything was
        served, nothing re-dispatched)."""
        self._journal_served = {}
        self._journal_served_decision = None
        self._journal_served_ordinal = 0

    def serve_fenced_crossing(self, receiver: str, method: str) -> tuple:
        """The §4 fenced-crossing seam, consulted at each fenced boundary crossing
        while a turn is re-plugged in journal-served mode. Returns
        `(served, outcome)`:

          * `served` True — this crossing is recorded COMPLETE in the journal for
            the decision being re-applied; `outcome` is the recorded return. The
            caller MUST NOT dispatch: the fenced extern already ran once, and the
            journal is the only evidence a fresh process has of it (§4 fenced row,
            "serve the recorded outcome, do not dispatch"). Dispatches zero times.
          * `served` False — no completed record for this crossing's ordinal, so
            it is running for the FIRST time on this base and the caller dispatches
            it normally. Counted in `_fenced_dispatch_count`, the non-vacuity
            witness: with the seam disabled a completed fenced crossing would fall
            here and re-dispatch, which the §7 exit test fails on.

        Outside journal-served mode every crossing is a first run (`served`
        False), so a live plug is unaffected. Ordinals are consumed in body order,
        matching the order `record_fenced_crossing_begin` assigned them at
        record time, so the re-plug and the recording line up crossing for
        crossing."""
        if self._journal_served_decision is None:
            self._fenced_dispatch_count += 1
            return (False, None)
        ordinal = self._journal_served_ordinal
        self._journal_served_ordinal += 1
        if ordinal in self._journal_served:
            return (True, self._journal_served[ordinal])
        self._fenced_dispatch_count += 1
        return (False, None)

    def _surface_digests(self) -> dict:
        """The across-restart content form of the surface CAS key, recomputed from
        the live composition (design 460 §3).

        issue #4397 (PERF-48): memoized, because a `state()` request — and the
        CAS check `_surface_expected` feeds — re-serialized the whole manifest
        and the whole class map per call although both move only when the
        surface moves. The memo key is the EXACT inputs of the computation, not
        the counters alone: the `self.ir` and `self._class_map` objects by
        identity, plus the `(generation, surfaceEpoch)` pair. Identity matters
        because `apply` rebinds `self.ir` to the candidate composition before it
        moves `_generation` (and a failed apply rolls the rebind back), so the
        counters alone would let a read inside that window memo the candidate's
        digest under the running generation and keep serving it after the
        rollback; a rebind of either object is a miss even when its content
        compares equal. The one in-place mutation of `self.ir` — the turn
        adoption in `_wire_turn` stage 2 — publishes itself by moving
        `_surface_epoch` in the same synchronous block, which the key carries.
        Reads that digest something other than the live pair (the decision
        record's and forward recovery's `_base_manifest_hash()` calls,
        `_class_map_digest(class_map=...)` over a merged candidate map) do not
        come through here and stay fresh. The answer is returned as a copy:
        a caller used to hold a fresh dict, and one that mutated its answer
        must not corrupt the memo for the next reader."""
        cached = self._surface_digests_cache
        if (cached is not None
                and cached[0] is self.ir
                and cached[1] is self._class_map
                and cached[2] == self._generation
                and cached[3] == self._surface_epoch):
            return dict(cached[4])
        digests = {"baseManifestHash": self._base_manifest_hash(),
                   "classMapDigest": self._class_map_digest()}
        self._surface_digests_cache = (self.ir, self._class_map,
                                       self._generation, self._surface_epoch,
                                       digests)
        return dict(digests)

    def _surface_expected(self) -> dict:
        """A snapshot of the current surface, in the shape a decision record's
        `expected` block carries (design 460 §2.1): the in-process pair
        `(generation, surfaceEpoch)` and the across-restart content digests. A
        later slice writes this at `admit-decided`; here it is the value
        `_cas_surface` compares against."""
        return {"generation": self._generation,
                "surfaceEpoch": self._surface_epoch,
                **self._surface_digests()}

    def _cas_surface(self, expected: dict) -> None:
        """Compare-and-swap the current surface against `expected`; raise
        `SessionError` on any drift (design 460 §3). The in-process transition
        (`applied`/`finalized`) compares the `(generation, surfaceEpoch)` pair;
        forward recovery across a restart compares the `baseManifestHash`/
        `classMapDigest` content digests, where the generation and epoch have died
        with the process. Whichever keys `expected` carries are checked, and the
        helper refuses if EITHER half moved — the epoch/generation pair or the
        content digests. In `_wire_turn` as it stands the stages run in one
        synchronous block with no `await` between them, so a mismatch is
        unreachable today; the check is here for the places the block will be split
        (the queued `_drain_pending_admits` path and the conductor's multi-process
        apply)."""
        live = self._surface_expected()
        drifted = [k for k, v in expected.items()
                   if k in live and live[k] != v]
        if drifted:
            detail = ", ".join(
                f"{k}: {expected[k]!r} -> {live[k]!r}" for k in drifted)
            raise SessionError(
                "surface changed since the decision was taken, so the admission "
                f"cannot be applied against it ({detail}). A decision must never "
                "be finalized onto a surface it did not see (design 460 §3).")

    def state(self, drain: bool = False) -> dict:
        # issue #2007: the compiler's own identity — `revision` and
        # `source_digest` — rides on BOTH branches, so a client can assert the
        # server it drives is the revision it pinned before it loads anything.
        identity = _identity.identity()
        if self._driver is None:
            # even with nothing loaded, the workspace's active leases (item 61)
            # are visible — an agent can survey who holds what before it loads.
            return {"loaded": False, "leases": self.leases.document(),
                    "loopAxes": self.loop_axes(), **identity}
        driver = self._driver
        manifest = (self.ir or {}).get("manifest") or {}
        paused_now = self.slo_paused()
        return {
            "loaded": True,
            "components": [
                _component_state(driver, name, fiber)
                for name, fiber in driver.fibers.items()
            ],
            "loadOrder": manifest.get("loadOrder") or [],
            # item 372: the provided-key report derives from ROOT itself, so a
            # key is listed loaded IFF it actually has a live provider. A fiber
            # left ACTIVE by a cancelled deferred activation, with no provision
            # in ROOT, can never be reported as providing its key here.
            "providedKeys": sorted(driver.resolved_keys()),
            "canRollback": self.previous is not None,
            "recording": self.recorder is not None,
            "generation": self._generation,
            "history": [e["generation"] for e in self._history],
            "canUndo": len(self._history) >= 2,
            # item 473: present ONLY while a pause this session's own SLO
            # contract armed is in force, so a session under no contract — and a
            # session whose contract held — reports exactly what it reported
            # before the producer existed.
            **({"slo": {"paused": True, "latch": paused_now.get("latch"),
                        "resumable": paused_now.get("resumable"),
                        "reason": paused_now.get("reason")}}
               if paused_now is not None else {}),
            # active component leases (item 61): holder, component, expiry — the
            # multi-agent workspace, visible before anyone acts.
            "leases": self.leases.document(),
            # design 460 Slice 0: the surface-CAS primitives. The in-process key
            # is `(generation, surfaceEpoch)`; `baseManifestHash`/`classMapDigest`
            # are its across-restart content form, recomputed from the LIVE
            # composition (never trusted from a record). Gated on the policy, like
            # the auto-approve metrics below, so an off-policy `state()` stays
            # byte-identical — the sessions that carry class-(c) authority (and so
            # will drive the two-phase commit) are exactly the policy-enabled ones.
            **({"surfaceEpoch": self._surface_epoch, **self._surface_digests()}
               if self.approval_policy is not None else {}),
            # item 246: the auto-approve metrics, present only when a policy is
            # configured (off-policy `state()` is byte-identical).
            **({"approval": self.approval_metrics()}
               if self.approval_policy is not None else {}),
            # issue #1738: the six agent-loop axes, always.
            "loopAxes": self.loop_axes(),
            # issue #2007: the compiler that answered (see the not-loaded
            # branch above) — last, so the composition fields keep their order.
            **identity,
            **({"trace": driver.drain_events()} if drain else {}),
        }

    def loop_axes(self) -> dict:
        """The agent-loop axes of issue #1738 (`revl.mcp.loop_axes`), each a
        numerator, a denominator and their ratio, cumulative for the session.
        Issue #2690 adds the current unit's attempt count and, only when the
        operator configured one, the remaining budget.

        The attempt count is read against the unit live NOW (the loaded
        composition, its load epoch and its generation): the counter's reset
        is lazy, so a fresh load or a new generation must be visible here
        immediately rather than at the next verdict. A successful load's own
        response goes through `state()`, so it shows the new unit too; a
        failed load moved none of the three and still shows the old count."""
        from .loop_axes import attempt_unit  # noqa: PLC0415
        return self._loop_axes.document(self._owner, self.attempt_limit,
                                        unit=attempt_unit(self))

    def record_tool_call(self, name: str, arguments: dict, payload: dict,
                         ir_before: dict | None) -> None:
        """Feed one finished MCP tool call to the loop axes. `ir_before` is the
        running composition before the handler ran; the components that differ
        from it now are the ones the call touched."""
        from .loop_axes import EDIT_TOOLS  # noqa: PLC0415
        touched = None
        if name in EDIT_TOOLS and self.ir is not ir_before:
            from .operator import _changed_targets  # noqa: PLC0415
            touched = [component for component, _ in
                       _changed_targets(ir_before or {}, self.ir or {})]
        self._loop_axes.record_tool(name, arguments, payload, touched)

    def _loop_call_class(self, key: str, method: str):
        """The class of a call's reach for the loop axes: the policy's own class
        map when there is one, else a policy-independent one for the live
        generation. `False` when the call cannot be classified."""
        class_map = self._class_map
        if class_map is None and self.ir is not None:
            cached = self._loop_class_map
            if cached is None or cached[0] is not self.ir:
                from .approval import ClassMap  # noqa: PLC0415 — lazy, no cordis
                try:
                    cached = (self.ir, ClassMap(self.ir))
                except Exception:  # noqa: BLE001 — unclassifiable, counted as such
                    cached = (self.ir, None)
                self._loop_class_map = cached
            class_map = cached[1]
        reach = class_map.classify_call(key, method) if class_map is not None else None
        return False if reach is None else reach["class"]


def _decision_id_of(sources: dict, granted, base_manifest_hash: str | None,
                    seq: int) -> str:
    """The `decisionId` of an admission (design 460 §2.1): a sha256 over the turn
    source digest, the granted set, the base manifest hash and the WAL seq the
    `admit-decided` record occupies. The seq makes two admits of the same turn
    text against the same base — at different points in one session — distinct
    durable decisions; the rest binds the id to exactly the surface and source it
    was taken against. Pure and recomputable, so forward recovery re-derives the
    same id from the recorded bundle."""
    import json  # noqa: PLC0415 — stdlib
    payload = json.dumps(
        {"sources": sources or {}, "granted": sorted(granted or ()),
         "baseManifestHash": base_manifest_hash, "seq": seq},
        sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _base_manifest_hash_of(ir: dict | None) -> str | None:
    """The content digest of a composition's manifest (design 460 §3). Pure and
    recomputable — the forward-recovery discipline is that this is DERIVED from the
    restored base, never read back from a decision record. `None` for a composition
    with no manifest (nothing loaded)."""
    manifest = (ir or {}).get("manifest")
    if manifest is None:
        return None
    import json  # noqa: PLC0415 — stdlib
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


#: IR keys the lowerer emits as layout: the `line` a comment or a blank line
#: above a node moves, and the `file` a hole node was read from. They are
#: dropped only where they are layout, on an IR node (a dict whose `step` or
#: `kind` is the lowerer's string tag), plus the top-level `source` a component
#: entry carries, which the signatures drop explicitly. They are NOT dropped by
#: bare key name at any depth: a spawn `config` map is keyed by the AUTHOR's
#: config-field names, so a field named `line` or `file` there is code, and
#: dropping it would let a successor change the config a live instance is
#: re-seated with and still compare equal. A config map can also carry a field
#: named `kind` or `step`, so the node test reads the tag's TYPE, not the key. This is load-bearing for the #2423 follow-up: a spawn step
#: carries a `line`, so a leading comment above the live nested template (or
#: above a top-level helper the template reaches, whose `break` carries one)
#: used to move `_template_code` and refuse a textually identical template with
#: STATE_UNDISCLOSED.
_LAYOUT_ONLY_IR_KEYS = frozenset({"line", "file"})


def _code_shape(value):
    """`value` with the layout-only keys the lowerer emits dropped.

    A layout key is dropped only where it is layout: on an IR node (a dict
    whose `step` or `kind` is the lowerer's string tag, such as a `break`, a
    `spawn` or a hole), never on a `config` map keyed by author field names.
    The tag must be a STRING: a config map can carry an author field named
    `line`, `file`, `kind` or `step` (its value is a lowered expression dict,
    not a tag), and a key-presence test would drop a sibling `line`/`file` there
    again. `line` keeps a component's identity independent of where a comment
    or a blank line puts it; `file` is the hole node's source path. A component
    entry's top-level `source` is dropped by the signatures that know it is the
    entry, not a config map."""
    if isinstance(value, dict):
        node = (isinstance(value.get("step"), str)
                or isinstance(value.get("kind"), str))
        return {k: _code_shape(v) for k, v in value.items()
                if not (node and k in _LAYOUT_ONLY_IR_KEYS)}
    if isinstance(value, list):
        return [_code_shape(v) for v in value]
    return value


def _component_signature(comp: dict) -> str:
    """The content digest of ONE component's IR entry — its CODE IDENTITY, as
    opposed to its name (roadmap item 334).

    An item-251 distilled rule is reviewed against an enumerated blast set of
    component NAMES (`_auto_reviewed`, the §6 A1 H1 bind). That bind holds only
    while a name keeps meaning the code it meant when the operator reviewed it,
    and under every door that admits source whose AUTHOR is untrusted — item
    334's `Gate.propose` above all, where the successor REPLACES the running
    composition — the author writes its own component names. Taking a reviewed
    name is therefore free, and the name-set bind cannot see it.

    `source` (the file the component was declared in) is excluded: it is the
    spelling of a path, not of the component, and it moves for reasons that are
    not changes of code (a composition re-compiled from a different directory,
    `propose`'s `candidate.rvl` staging name). The lowerer's layout-only fields
    (`_LAYOUT_ONLY_IR_KEYS`, dropped only on the IR nodes that carry them) are
    excluded too: a `line` is where the node sits in the file, and a component
    whose only move is a comment or a blank line above it is still the same
    code. A `config` map is keyed by the AUTHOR's field names, so a field named
    `line` or `file` there is code and is kept. Everything that IS the
    component — its `body`, the keys it `provides`, what it `requires`, its
    `config` declaration — is in, canonicalized the way every other digest here
    is."""
    import json  # noqa: PLC0415 — stdlib
    entry = {k: v for k, v in comp.items() if k != "source"}
    payload = json.dumps(_code_shape(entry), sort_keys=True,
                         separators=(",", ":"), default=_plain)
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _reached_code_names(node, acc: set) -> set:
    """Every top-level function or extern name an IR subtree calls or refers
    to, accumulated into `acc`. The walk is the admission gate's
    `_ir_referenced_names`, the one definition of the lowered IR's naming rule:
    a call or emission is a `fn` node, a bare reference the lowerer resolved to
    a module fn or an extern is a `var` node, and both name it in `name`. A
    local binding and a field or method label name neither. Delegating rather
    than re-spelling the kinds here is what keeps this template-code walk and
    the gate's fail-closed reach check from drifting apart."""
    _ir_referenced_names(node, acc)
    return acc


def _spawn_holders(ir: dict, name: str) -> set:
    """Every component that (transitively) HOLDS a spawn handle to `name`: the
    reverse of the instance graph (`docs/design-v2-instances.md`).

    A `spawn C` in a component's body — activation step or `provide` method
    alike — takes a handle whose reads reach C's live instance. So the code
    that can OBSERVE a live instance's state is not only C: it is also every
    component that spawns C, and every component that spawns those. A
    successor that leaves C byte-identical but rewrites its spawner's method to
    read through the migrated handle still crosses the trust boundary
    (#2423 follow-up review), so those holders are part of C's identity.

    Returns the holder names, excluding `name` itself; empty when nothing
    spawns it."""
    parents: dict = {}

    def walk(node, holder: str) -> None:
        if isinstance(node, dict):
            if node.get("kind") == "spawn" and isinstance(
                    node.get("component"), str):
                parents.setdefault(node["component"], set()).add(holder)
            for value in node.values():
                walk(value, holder)
        elif isinstance(node, list):
            for value in node:
                walk(value, holder)

    for comp in ir.get("components") or []:
        holder = comp.get("name")
        if holder:
            walk(comp.get("body") or [], holder)
    holders: set = set()
    frontier = [name]
    while frontier:
        for parent in parents.get(frontier.pop(), ()):
            if parent != name and parent not in holders:
                holders.add(parent)
                frontier.append(parent)
    return holders


def _template_code(ir: dict, name: str):
    """The code identity of a template (#2423 follow-up): its component entry,
    every top-level function and extern it calls or refers to, the components
    that provide the services it (transitively) requires, the components that
    (transitively) spawn it and so hold a handle to its live instances, AND the
    components that consume a service the template or one of its holders
    provides.

    `_component_signature` alone names code that lives in the component. A
    template whose body calls a helper from a `use`-reached module keeps the
    same component entry when that module changes (the helper is a top-level
    `functions` entry); and a template whose body calls a required service keeps
    its entry while the provider it calls changes. Both move the code a live
    instance's state is re-seated onto and can observe, so both are part of the
    template's identity here. A component the template does not reach is not.

    The reverse spawn edges are half the observation surface
    (`_spawn_holders`). The item-10 live-instance channel correlates old and new
    by the template's NAME, and capture re-seats the operator's state onto the
    successor's instances; the successor's HOLDER then reads that state through
    its own spawn handle. A supervisor rewritten to expose the migrated state
    while `Worker` stays byte-identical is therefore a change of the code the
    state is re-seated under, and refuses here rather than migrating.

    The other half is the SERVICE CONSUMERS of the template and its holders. A
    holder's provided method can return the migrated state (`Supervisor.read`
    calls `w.store.get`), so any component that requires that service can call
    through to the operator's live state. A successor that ADDS such a consumer
    adds new code that could not read the state before the capture existed, and
    leaves every existing component byte-identical, so the consumer names have
    to be part of the identity or that additive edit walks past the disclosure
    gate (the #2679 post-merge finding). The relation is transitive: a component
    that requires a service a consumer provides can call through to the same
    value, so consumers of consumers are in too.

    Every side is normalized by `_code_shape` before comparison: the component
    signature already was, and so are the reached entries, so a helper whose
    only move is a comment or a blank line above it is still the same code.

    Returns `(component signatures, reached code)`, or `None` when the
    composition declares no such component."""
    components = {c["name"]: c for c in ir.get("components") or []
                  if c.get("name")}
    if name not in components:
        return None
    functions = {f.get("name"): f for f in ir.get("functions") or []}
    externs = {e.get("name"): e for e in ir.get("externs") or []}
    providers: dict = {}
    consumers: dict = {}
    for comp in components.values():
        for key in comp.get("provides") or ():
            providers.setdefault(key, []).append(comp["name"])
        for key in comp.get("requires") or ():
            consumers.setdefault(key, []).append(comp["name"])
    reached: dict = {}
    seen: set = set()
    # `observers` is the state-observation surface: the template and its
    # holders, plus every component that (transitively) requires a service one
    # of them provides. Only an observer's provided keys pull in consumers; a
    # component the template merely CALLS cannot hand the state out again, and
    # its own identity is already in through the forward walk below.
    observers = _spawn_holders(ir, name) | {name}
    frontier = sorted(observers)
    while frontier:
        comp = components.get(frontier.pop())
        if comp is None:
            continue
        for key in comp.get("provides") or ():
            for consumer in consumers.get(key, ()):
                if consumer not in observers:
                    observers.add(consumer)
                    frontier.append(consumer)
    # The forward walk then covers the observers AND the code they call: their
    # body, the helpers they reach, and the providers of the services they
    # require. It is a separate pass because a component can enter `observers`
    # after it has already been seen as somebody's provider, and its own
    # consumers still have to be collected.
    frontier = sorted(observers)
    while frontier:
        cname = frontier.pop()
        if cname in seen:
            continue
        seen.add(cname)
        comp = components.get(cname)
        if comp is None:
            continue
        pending = [n for n in _reached_code_names(comp, set())
                   if n in functions or n in externs]
        while pending:
            fname = pending.pop()
            if fname in reached:
                continue
            reached[fname] = functions.get(fname) or externs.get(fname)
            for more in _reached_code_names(reached[fname], set()):
                if (more in functions or more in externs) and more not in reached:
                    pending.append(more)
        for key in comp.get("requires") or ():
            frontier.extend(providers.get(key, ()))
    code = {c: _component_signature(components[c])
            for c in seen if c in components}
    # The reached entries get the SAME layout drop as the component signature:
    # a helper's body carries a `line` on a `break`, so a comment above a
    # reached top-level fn would otherwise move this template's identity while
    # every component's text stayed identical, and refuse a migration that
    # changes no code. The entry's own `source`, when it has one, is excluded
    # like the component's, and nothing else is: a helper's `config` maps keep
    # their author-keyed fields.
    entries = {n: _code_shape({k: v for k, v in _plain(entry).items()
                               if k != "source"})
               for n, entry in reached.items()}
    return (code, entries)


def _class_map_digest_of(class_map) -> str | None:
    """The content digest of a `ClassMap` (design 460 §3): the per-(key, realm)
    provider assignments AND the per-scope worst-class fold, canonicalized (sorted,
    no whitespace variance) and hashed. `None` when there is no class map (policy
    off). Pure over the class map's derived facts, so two builds of the same
    composition digest identically, and any reclassification of a provider's
    crossing — the class its scope folds to — moves the digest."""
    if class_map is None:
        return None
    import json  # noqa: PLC0415 — stdlib
    index = class_map.index
    # (key, realm) -> provider, sorted; the resolution surface a call classifies
    # against.
    providers = sorted([key, realm, provider]
                       for (key, realm), provider in index.provider_of.items())
    # scope id -> the class its reach closure folds to (the worst class over the
    # scope and everything it reaches). `_reach` is the checked fold every gate
    # decision already reads; a provider whose crossing is reclassified (an
    # `emission` that gains a registered inverse, say) folds to a different class
    # here and the digest moves — the load-bearing case in §3.
    classes = sorted([sid, (reach.get("class") or "")]
                     for sid, reach in class_map._reach.items())
    payload = json.dumps({"providers": providers, "classes": classes},
                         sort_keys=True, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _ir_has_approval_edges(ir: dict) -> bool:
    """Whether any emit step in the IR carries a `with a` approval edge (item
    246). Cheap structural walk over the lowered body, used to switch the runtime
    frame check on only for programs that use the surface (byte-identity else)."""
    def walk(node) -> bool:
        if isinstance(node, dict):
            if node.get("step") == "emit" and node.get("approval") is not None:
                return True
            return any(walk(v) for v in node.values())
        if isinstance(node, list):
            return any(walk(v) for v in node)
        return False
    return walk(ir.get("components") or [])


def _fiber_activation_error(fiber) -> dict | None:
    """The error a FAILED fiber's activation raised, as `{type, message}`, or
    None. cordis records it on the fiber (`_error`, fiber.py) and lands the
    fiber FAILED; it is the only place the exception survives (issue #1895).

    The message is funnelled through the same `confidential` registry the
    runtime and the bridge read (issue #3142). A host body's exception text is
    free-form, so it can quote a registered `Secret[T]` value inside a longer
    sentence; `load()` and `state()` hand this dict back to the caller, and the
    rollback reason is built from the same reading. The scrub is exact-valued,
    so an error that quotes no registered secret is unchanged."""
    err = getattr(fiber, "_error", None)
    if err is None:
        return None
    from .._process_runner import redact_text  # noqa: PLC0415 — lazy: one sink only
    return {"type": type(err).__name__, "message": redact_text(str(err))}


def _component_state(driver, name: str, fiber) -> dict:
    """One `components` row of `state()`. A FAILED component also carries the
    error its activation raised, so the state that says it failed says why
    (issue #1895); every other row is unchanged."""
    row = {"name": name, "state": driver.FiberState(fiber.state).name}
    error = _fiber_activation_error(fiber)
    if error is not None:
        row["error"] = error
    return row


def _failed_provider_reason(driver, key: str) -> str | None:
    """Why a key has no provider when the reason is that its provider's
    activation raised: the provider and the error, not "inactive" (issue
    #1895)."""
    from ..run import provision_placements  # noqa: PLC0415 (lazy: run pulls cordis)
    for name, _realm in provision_placements(driver.ir or {}, key):
        error = _fiber_activation_error(driver.fibers.get(name))
        if error is not None:
            return (f"key {key!r} has no provider: its provider `{name}` failed "
                    f"to activate: {error['type']}: {error['message']}")
    return None


def _unserved_key_message(driver, key: str) -> str:
    """Why a declared key has no value to call (issue #1513), naming the
    provider and its realm rather than guessing "inactive", and the error its
    provider's activation raised when that is the reason (issue #1895)."""
    from ..run import unserved_key_reason  # noqa: PLC0415 (lazy: run pulls cordis)
    return (_failed_provider_reason(driver, key)
            or unserved_key_reason(driver.ir or {}, key)
            or f"key {key!r} is declared but not currently provided "
               "— its provider is inactive")


def _plain(value):
    """Best-effort JSON-able rendering of a service call's result."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if hasattr(value, "__dict__") and vars(value):
        return {k: _plain(v) for k, v in vars(value).items() if not k.startswith("_")}
    return repr(value)

"""Backwards replay: time-travel over a component's effect accumulator.

The paradigm already keeps, at runtime and in order, the one thing a debugger
normally has to guess at — *the inverse of every effect that ran*.  G7 unwinds
that accumulator LIFO on teardown.  This module unwinds it **partially**, to an
arbitrary point, and leaves the component live instead of tearing it down.  See
``docs/replay.md`` for the model and, more importantly, for what it refuses to
promise.

How the recording is obtained
-----------------------------
Emitted output is **not** changed — the golden files and the cross-tier emit
matrix stay byte-identical.  Instead, recording is an opt-in wrapper installed
around a component's ``apply``: the emitted body is handed a delegating
:class:`_RecordingContext` in place of the real ``cordis`` context, and every
accumulator event flows through it:

===============================  ==================================
emitted shape                    what the recorder sees
===============================  ==================================
``frame.install(_body)``         ``ctx.effect(_body, 'C/body')``
``yield lambda: undo()``         a yield out of that generator
``yield ctx.provide('k')``       ``ctx.provide`` + its own yield
``yield frame.drain``            the accumulator hinge
``yield None``                   the A1 iteration boundary
``frame.acquire(label, …)``      ``ctx.effect(_setup, label)``
``frame.adopt(ctx.effect(…))``   ``ctx.effect(fn, label)``
``ctx.db.execute(sql)``          an **emission** (from the IR's
                                 ``emission`` flag on the method)
===============================  ==================================

Two classification rules are worth stating because they are assumptions about
the emitter's shape rather than facts about the runtime, and
``tests/test_replay.py`` pins both against the real emitter:

1. A provision is identified by **object identity** — the value the recorder
   handed back from ``ctx.provide(key)`` is the value the body yields next.
   No guessing.
2. A *compensation* (A5) is identified by **source adjacency**: the emitter
   writes an ``emit`` step's call and its ``yield lambda: <compensate>`` on
   consecutive lines, so an inverse whose ``co_firstlineno`` is exactly one
   past a recorded emission's call site is that emission's compensation.
   Anything else is an ordinary inverse.  A misclassification here would
   downgrade a compensation to an inverse (or vice versa) in the *report*; it
   cannot make an un-runnable thing run.

Everything recording touches is opt-in.  With recording off, ``apply`` is the
emitted function, the real context is passed straight through, and this module
is never imported.
"""

from __future__ import annotations

import ast
import contextvars
import inspect
import itertools
import json
import operator
import os
import sys
from typing import Any, Callable, Optional

# The confidentiality choke point (item 256 Slice 3): `confidential.py`, the
# sibling module this recorder and the runtime both read, so a `Secret[T]` value
# is redacted in ONE place rather than at each printer. The fallback covers this
# module being loaded BY PATH with its own directory off `sys.path`. Continuing
# without it would mean continuing to leak, so this raises rather than degrades.
try:
    import confidential
except ModuleNotFoundError:  # pragma: no cover — path-loaded copy of this module
    import importlib.util as _importlib_util

    _confidential_spec = _importlib_util.spec_from_file_location(
        "confidential",
        os.path.join(os.path.dirname(os.path.abspath(__file__)),
                     "confidential.py"))
    confidential = _importlib_util.module_from_spec(_confidential_spec)
    _confidential_spec.loader.exec_module(confidential)
    sys.modules.setdefault("confidential", confidential)

def _note_emission_index(component: str, index: int,
                         sink: Optional[Callable] = None) -> None:
    """Item 242: tell the runtime which crossing is being recorded right now.

    The item-121 model-hop observation is measured at the `validate_retry` seam,
    which runs AROUND the completion call — so the crossing is recorded first,
    inside `make_call`, and the seam can bind its numbers to this exact step
    instead of leaving the driver to infer a crossing at read time from a
    fiber-wide register (which the newest-first `step_back` walk mis-attributed).

    Item 250 Slice 3a publishes `sink` beside the marker: the callable that
    appends this crossing's durable `model-decision` record, present only when
    the timeline has a WAL attached. Passed only when set, so a stub runtime
    with the pre-3a two-argument signature still works.

    Resolved through `sys.modules` with a lazy import fallback, and a NO-OP when
    the runtime is not importable: this module's promise is that a timeline is
    pure python over the accumulator, so publishing a marker must never be what
    makes recording fail. Losing the marker only degrades the hop to absent.
    """
    mod = sys.modules.get("runtime")
    if mod is None:
        try:
            import runtime as mod  # noqa: PLC0415 — lazy, keeps replay standalone
        except Exception:  # noqa: BLE001 — recording must not depend on this
            return
    note = getattr(mod, "revl_note_emission_index", None)
    if note is None:
        return
    if sink is None:
        note(component, index)
    else:
        note(component, index, sink)


def _replay_serve(component: str, index: int) -> Optional[tuple]:
    """Item 250 Slice 3b: ask the runtime whether the crossing just recorded is
    a model completion answered from the record under exact replay.

    Returns ``(answer,)`` when it is, None when the crossing runs live. Resolved
    through `sys.modules` like :func:`_note_emission_index`, and None when the
    runtime is not loaded: nothing could have engaged a replay source then. A
    refusal the source raises (no recorded answer) propagates, because under
    exact replay a missing answer must stop the run, never call the host."""
    mod = sys.modules.get("runtime")
    if mod is None:
        return None
    serve = getattr(mod, "revl_replay_serve", None)
    if serve is None:
        return None
    return serve(component, index)


def _durable_inverse(entry: Any) -> Optional[dict]:
    """Ask the runtime whether this registered inverse DESCRIBES ITSELF
    (item 130 §4.9), or None when it does not.

    The answer is `{"resource": ..., "op": ...}`: a durable cursor is a position
    a provider holds, so its referent outlives the process and its inverse is a
    call a fresh process can make. Everything else — a closure, a lambda, a
    provision withdrawal — answers None, which is §4.9's default and the honest
    one.

    Resolved through `sys.modules` with a lazy import fallback and a None when
    the runtime is not importable, the same contract
    :func:`_note_emission_index` states above and for the same reason: this
    module's promise is that a timeline is pure python over the accumulator, so
    asking the runtime a question must never be what makes recording fail. The
    seam is a single module-level `def` on the runtime side rather than a pair
    of attributes on the disposer, so nothing but its name crosses this boundary
    and `tools/check_runtime_seams.py` can assert it is defined exactly once
    with the one argument passed here (issue #292)."""
    mod = sys.modules.get("runtime")
    if mod is None:
        try:
            import runtime as mod  # noqa: PLC0415 — lazy, keeps replay standalone
        except Exception:  # noqa: BLE001 — recording must not depend on this
            return None
    describe = getattr(mod, "revl_durable_inverse", None)
    if describe is None:
        return None
    answer = describe(entry)
    return answer if isinstance(answer, dict) else None


__all__ = [
    "GUARANTEE", "IrreversibleStep", "KINDS", "Recorder", "ReplayError",
    "Step", "Timeline",
    # crash recovery (roadmap item 47): the accumulator as a write-ahead log
    "WAL_VERSION", "WAL_GUARANTEE", "WriteAheadLog", "inverse_descriptor",
    "boundary_of",
    # item 250 Slice 3a: the durable model-decision record
    "RECORD_MODEL_DECISION",
    # issue #2713: the determinism fact a value re-run rests on
    "RECORD_DETERMINISM",
]


# ---------------------------------------------------------------------------
# vocabulary
# ---------------------------------------------------------------------------

KIND_EFFECT = "effect"            # an author-declared effect + its inverse
KIND_PROVISION = "provision"      # ctx.provide(key); the inverse withdraws it
KIND_EMISSION = "emission"        # a boundary crossing — NOT revertible
KIND_COMPENSATION = "compensation"  # A5: best-effort cleanup for an emission
KIND_BOUNDARY = "boundary"        # A1 iteration boundary (`yield None`)
KIND_HINGE = "hinge"              # `yield frame.drain` — runtime scaffolding
KIND_OPAQUE = "opaque"            # a disposer the recorder cannot describe

KINDS = (KIND_EFFECT, KIND_PROVISION, KIND_EMISSION, KIND_COMPENSATION,
         KIND_BOUNDARY, KIND_HINGE, KIND_OPAQUE)

#: item 250 (session branching), Decision 2: the capability tokens a witnessed
#: inverse may declare and still be provably HOST-CONFINED — its rewind crosses
#: no boundary, so the scope-gated fork rewind may run it. `fs` is the witnessed
#: filesystem authority (a reach inside `REVL_FS_WORKSPACE`). Every other token
#: (net/ipc/mail/http/db/...) names an OUTBOUND crossing, so an inverse whose
#: scope includes it is enumerated as `wouldCrossOnRewind` and NEVER run — the
#: headline correctness point that keeps the fork rewind from itself PUT-ing a
#: preimage to a remote endpoint mid-fork (the CRITICAL the review found).
HOST_CONFINED_CAPS = frozenset({"fs"})

#: item 250 Slice 3a: the WAL record kind that makes one model decision durable
#: (docs/design/250-session-branching.md, Slice 3a). Written by
#: :meth:`WriteAheadLog.record_model_decision` right after the completion
#: crossing's own `effect` record, keyed on `{component, stepIndex}`. Mirrored
#: into ``revl.wal.RECORD_MODEL_DECISION`` and pinned by
#: ``test_wal_core_agrees_with_py_replay`` so the writer and the offline reader
#: cannot drift on the name.
RECORD_MODEL_DECISION = "model-decision"

#: Issue #2713: the WAL record kind that makes a recorded VALUE re-run sound.
#: Written by :meth:`WriteAheadLog.record_determinism`, it names the RNG seed and
#: the clock readings the run ran under. Mirrored into
#: ``revl.wal.RECORD_DETERMINISM``; the reader reports its absence as the
#: `seedsAndClock` fact rather than assuming a determinism the record does not
#: establish.
RECORD_DETERMINISM = "determinism"


# ---------------------------------------------------------------------------
# item 121 Slice 2: the model-hop value-flow bridge (docs/design/121-revl-trace.md
# §2.2). The recorder owns `Step.index`, the ONE identity that already crosses
# the runtime/driver boundary; the `validate_retry` seam and the emitter-marked
# downstream crossing live in the sibling `runtime` module. This module refuses
# to import that module eagerly — it is loaded on its own path precisely because
# it needs no cordis — so the bridge is looked up in `sys.modules` at call time
# and honest-degrades to "no bridge" when the runtime is not loaded (in which
# case nothing minted a token either).
# ---------------------------------------------------------------------------

_MODEL_TRACE_IMPORT_TRIED = False


def _model_trace():
    """The sibling `runtime` module's item-121 bridge, or None."""
    global _MODEL_TRACE_IMPORT_TRIED
    module = sys.modules.get("runtime")
    if module is None and not _MODEL_TRACE_IMPORT_TRIED:
        _MODEL_TRACE_IMPORT_TRIED = True
        try:
            import runtime as module  # noqa: PLC0415 — sibling, loaded by path
        except ImportError:  # pragma: no cover — no runtime in this process
            module = None
    if module is None or not hasattr(module, "revl_take_produced_by"):
        return None
    return module


def scope_host_confined(scope: Optional[dict]) -> bool:
    """Whether an inverse's recorded capability SCOPE is provably host-confined
    (item 250, Decision 2). The fork rewind runs an inverse ONLY when this is
    true; anything else is enumerated, never fired.

    `None` is an *ABSENT* scope: nothing durable says what the step declared, so
    the effect is UNPROVEN and reads as CROSSING. It does NOT mean "no declared
    boundary-crossing capability" — the recorder states that case explicitly as
    `{"caps": []}` (:func:`_declared_scope`, item 872), so an absent scope can
    only be a record written before item 872, or by something that did not state
    what it observed. Reading it as confined was a fail-OPEN inversion: an
    UNKNOWN *token* already reads as crossing, while a *missing* scope read as
    confined, so the one input no recorder could vouch for was the one assumed
    safe (issue 872). Every pre-872 WAL therefore has its witnessed effects
    enumerated by a fork rewind rather than fired.

    A scope with an explicit `confined` (item 373 reach) or `sandbox` (item 411
    envelope) flag is host-confined. A scope carrying `caps` is confined ONLY
    when every token is in :data:`HOST_CONFINED_CAPS`; a single outbound token
    (network/IPC/...) makes it cross, an empty `caps` list (a declaration of no
    capability) is confined, and an UNKNOWN token also reads as crossing
    (fail-safe: the honest direction is to enumerate, never to run)."""
    if scope is None:
        return False
    if scope.get("sandbox") or scope.get("confined"):
        return True
    caps = tuple(scope.get("caps") or ())
    if not caps:
        return True
    return all(cap in HOST_CONFINED_CAPS for cap in caps)

#: The single sentence this module is allowed to claim after a step-back.
#: Deliberately not "state was restored" — see docs/replay.md §"What this
#: cannot promise".
GUARANTEE = (
    "the inverses registered for the unwound steps ran, newest first (LIFO). "
    "Whether that restores state is the application's own equivalence, not "
    "something the runtime observes or asserts."
)

#: The helper functions a `bisect` predicate may CALL.  A predicate is an
#: expression over the `inspect` view, so it needs the comprehension/aggregate
#: helpers and nothing that touches the world.  `_eval_predicate` resolves
#: these by name — the predicate is INTERPRETED, never eval()'d (issue #4459):
#: restricting `__builtins__` alone is trivially bypassable in CPython through
#: attribute access on literals, which needs no builtin at all.
_SAFE_BUILTINS = {
    name: getattr(__import__("builtins"), name) for name in (
        "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float",
        "int", "len", "list", "max", "min", "range", "repr", "reversed",
        "set", "sorted", "str", "sum", "tuple", "zip",
        "True", "False", "None",
    )
}


class ReplayError(RuntimeError):
    """The timeline cannot do what was asked."""


class WALIntegrityError(RuntimeError):
    """A WAL failed an integrity gate on read (item 413).

    The py backend's own copy of the reader gate, kept behaviourally identical
    to :class:`revl.wal.WALIntegrityError`. Raised for an unsupported header
    ``walVersion`` or for MID-FILE corruption (an unparseable line with valid
    records after it); a torn TRAILING line stays tolerated. Fails closed rather
    than silently dropping a committed record on the cleanup path.
    """


class IrreversibleStep(ReplayError):
    """Stepping back would cross an emission that has no compensation.

    Refused by default rather than silently skipped: an unwind that steps
    over a boundary crossing has not returned the world to step *k*, and a
    debugger that reported otherwise would be lying.  Pass ``force=True`` to
    cross anyway — the report then carries the crossed emissions explicitly.
    """

    def __init__(self, message: str, emissions: list) -> None:
        super().__init__(message)
        self.emissions = emissions


# ---------------------------------------------------------------------------
# bisect predicate interpreter (issue #4459)
# ---------------------------------------------------------------------------

#: The binary operators a predicate may use.  ``Pow`` is refused on purpose:
#: ``9**9**9`` would hang the probe loop, and no inspect-view predicate needs
#: exponentiation.
_BINARY_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
}

#: The comparisons a predicate may use, chained form included.
_COMPARE_OPS = {
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.In: lambda a, b: a in b,
    ast.NotIn: lambda a, b: a not in b,
    ast.Is: lambda a, b: a is b,
    ast.IsNot: lambda a, b: a is not b,
}


def _refused(what: str) -> ReplayError:
    """The error a predicate shape outside the whitelist raises."""
    return ReplayError(
        f"bisect predicate refused: {what} — a predicate is interpreted over "
        "the inspect view, never eval()'d, so it cannot reach attribute "
        "chains, lambdas or dunder access (issue #4459)")


def _eval_predicate(node: ast.AST, names: dict) -> Any:
    """Interpret one predicate AST node over the inspect-view ``names``.

    This is the whole evaluator: there is no eval() anywhere in the path
    (issue #4459).  Every node type not handled here is REFUSED, which is what
    makes the sandbox hold — attribute access exists only as ``.get`` on a
    dict row (see :func:`_eval_predicate_call`), calls exist only to the
    whitelisted helpers in ``_SAFE_BUILTINS``, and no handled node type can
    name ``__class__``, ``__subclasses__`` or ``__globals__``.
    """
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.Name):
        if node.id in names:
            return names[node.id]
        if node.id in _SAFE_BUILTINS:
            return _SAFE_BUILTINS[node.id]
        raise NameError(f"name {node.id!r} is not defined in the inspect view")
    if isinstance(node, ast.BoolOp):
        if not isinstance(node.op, (ast.And, ast.Or)):
            raise _refused(f"boolean operator {type(node.op).__name__}")
        result: Any = True if isinstance(node.op, ast.And) else False
        for value in node.values:
            result = _eval_predicate(value, names)
            if isinstance(node.op, ast.And) and not result:
                return result
            if isinstance(node.op, ast.Or) and result:
                return result
        return result
    if isinstance(node, ast.UnaryOp):
        operand = _eval_predicate(node.operand, names)
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub):
            return -operand
        if isinstance(node.op, ast.UAdd):
            return +operand
        raise _refused(f"unary operator {type(node.op).__name__}")
    if isinstance(node, ast.BinOp):
        op = _BINARY_OPS.get(type(node.op))
        if op is None:
            raise _refused(f"binary operator {type(node.op).__name__}")
        return op(_eval_predicate(node.left, names),
                  _eval_predicate(node.right, names))
    if isinstance(node, ast.Compare):
        left = _eval_predicate(node.left, names)
        for op, comparator in zip(node.ops, node.comparators):
            fn = _COMPARE_OPS.get(type(op))
            if fn is None:
                raise _refused(f"comparison {type(op).__name__}")
            right = _eval_predicate(comparator, names)
            if not fn(left, right):
                return False
            left = right
        return True
    if isinstance(node, ast.Subscript):
        value = _eval_predicate(node.value, names)
        sl = node.slice
        if isinstance(sl, ast.Slice):
            index = slice(
                None if sl.lower is None else _eval_predicate(sl.lower, names),
                None if sl.upper is None else _eval_predicate(sl.upper, names),
                None if sl.step is None else _eval_predicate(sl.step, names))
        else:
            index = _eval_predicate(sl, names)
        return value[index]
    if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
        if any(isinstance(e, ast.Starred) for e in node.elts):
            raise _refused("starred container elements")
        items = [_eval_predicate(e, names) for e in node.elts]
        if isinstance(node, ast.List):
            return items
        if isinstance(node, ast.Tuple):
            return tuple(items)
        return set(items)
    if isinstance(node, ast.Dict):
        out = {}
        for key, value in zip(node.keys, node.values):
            if key is None:
                raise _refused("dict unpacking {**x}")
            out[_eval_predicate(key, names)] = _eval_predicate(value, names)
        return out
    if isinstance(node, ast.IfExp):
        branch = node.body if _eval_predicate(node.test, names) else node.orelse
        return _eval_predicate(branch, names)
    if isinstance(node, ast.Call):
        return _eval_predicate_call(node, names)
    if isinstance(node, (ast.GeneratorExp, ast.ListComp,
                         ast.SetComp, ast.DictComp)):
        return _eval_predicate_comprehension(node, names)
    raise _refused(type(node).__name__)


def _eval_predicate_call(node: ast.Call, names: dict) -> Any:
    """Call only a whitelisted helper or ``.get`` on a dict row.

    The func must be a Name resolving to one of the ``_SAFE_BUILTINS``
    helpers, or the attribute ``get`` whose receiver interprets to a dict —
    the one method an inspect-view predicate needs (``s.get('origin')``).
    Every other call shape — a lambda, an attribute chain, a scope value — is
    refused, which is what keeps ``().__class__.__bases__[0]...`` out
    (issue #4459).
    """
    if isinstance(node.func, ast.Name):
        func = _eval_predicate(node.func, names)
        if not any(func is helper for helper in _SAFE_BUILTINS.values()):
            raise _refused(f"calling {node.func.id!r}, not a whitelisted "
                           "helper")
    elif isinstance(node.func, ast.Attribute):
        if node.func.attr != "get":
            raise _refused(f"attribute {node.func.attr!r}; only .get() on a "
                           "dict row is allowed")
        receiver = _eval_predicate(node.func.value, names)
        if not isinstance(receiver, dict):
            raise _refused(".get() on a value that is not a dict row")
        func = receiver.get
    else:
        raise _refused("a call whose func is neither a name nor .get()")
    if any(isinstance(a, ast.Starred) for a in node.args):
        raise _refused("starred call arguments")
    args = [_eval_predicate(a, names) for a in node.args]
    kwargs = {}
    for kw in node.keywords:
        if kw.arg is None:
            raise _refused("** unpacking in a call")
        kwargs[kw.arg] = _eval_predicate(kw.value, names)
    return func(*args, **kwargs)


def _eval_predicate_comprehension(node: ast.AST, names: dict) -> Any:
    """Interpret a generator/list/set/dict comprehension over view data.

    Each ``for`` iterable is interpreted in the enclosing scope and its
    target binds in a child scope, so a comprehension can filter and project
    the inspect view (``any(s.get('args') == [...] for s in accumulated)``)
    with no attribute access beyond ``.get``.  Generator expressions are
    realized eagerly into a list — the iterables are finite view rows.
    """
    scopes: list = []

    def bind(target: ast.AST, value: Any, env: dict) -> None:
        if isinstance(target, ast.Name):
            env[target.id] = value
            return
        if isinstance(target, (ast.Tuple, ast.List)):
            items = list(value)
            if len(items) != len(target.elts):
                raise ValueError("comprehension target length mismatch")
            for sub, item in zip(target.elts, items):
                bind(sub, item, env)
            return
        raise _refused(f"comprehension target {type(target).__name__}")

    def run(generators: list, env: dict) -> None:
        if not generators:
            scopes.append(env)
            return
        gen = generators[0]
        for item in _eval_predicate(gen.iter, env):
            inner = dict(env)
            bind(gen.target, item, inner)
            if all(_eval_predicate(cond, inner) for cond in gen.ifs):
                run(generators[1:], inner)

    run(list(node.generators), dict(names))
    if isinstance(node, ast.DictComp):
        return {_eval_predicate(node.key, env): _eval_predicate(node.value, env)
                for env in scopes}
    values = [_eval_predicate(node.elt, env) for env in scopes]
    if isinstance(node, ast.SetComp):
        return set(values)
    return values


# ---------------------------------------------------------------------------
# emitted-source registry (so a step can quote the line it came from)
# ---------------------------------------------------------------------------


class Sources:
    """filename -> emitted source, so a recorded step can quote its own line.

    Emitted modules are ``exec``'d from memory, so ``linecache`` cannot find
    them; the driver hands the text over here instead.
    """

    def __init__(self) -> None:
        self._lines: dict = {}

    def register(self, filename: str, text: str) -> None:
        self._lines[filename] = text.splitlines()

    def line(self, filename: Optional[str], lineno: Optional[int]) -> Optional[str]:
        lines = self._lines.get(filename or "")
        if not lines or not lineno or not (1 <= lineno <= len(lines)):
            return None
        return lines[lineno - 1].strip()


def _unguarded(value: Any) -> Any:
    """The disposer that sits underneath the runtime's Phase-1 guard.

    ``Frame._guard`` (backends/python/runtime.py) routes every disposer an
    activation body yields through a catch-and-record closure, and the
    recorder wraps the body from the OUTSIDE (``ctx.effect`` receives
    ``Frame._tracked(body)``), so the value that reaches
    :meth:`Timeline.record_yield` is the guard's closure, not the disposer
    ``ctx.provide`` or the emitted ``lambda: <undo>`` produced. Every such
    wrapper publishes the thing it wraps on ``_revl_entry`` (the same seam
    the runtime's own residue naming reads), so following that chain is what
    keeps a provision identified BY IDENTITY (its ``ctx.provide`` disposer)
    and an inverse's code site read from the author's own lambda rather than
    from runtime.py's guard.

    Pass-through when nothing is wrapped, so an un-guarded runtime (or a
    disposer the guard declined to wrap) behaves exactly as before.
    """
    seen: set = set()
    while True:
        seen.add(id(value))
        entry = getattr(value, "_revl_entry", None)
        if entry is None or id(entry) in seen:
            return value
        value = entry


def _code_site(value: Any) -> tuple:
    code = getattr(value, "__code__", None)
    if code is None:
        return None, None
    return code.co_filename, code.co_firstlineno


#: item 872: the scope the recorder records for an effect whose source declared
#: no boundary-crossing capability at all. Spelled out as an empty capability
#: LIST rather than left absent so that "no capability" stays distinguishable
#: from "nothing durable says" — see :func:`scope_host_confined`.
NO_DECLARED_CAPABILITIES = {"caps": []}


def _declared_scope(entry: Any) -> dict:
    """The capability scope the RECORDER observed for one yielded inverse.

    Item 872: the declared ``witnessed[caps]`` set reached the runtime only as
    the emitter's ``transactional(...)`` registration, was never written to the
    WAL, and so every record a real run wrote carried no ``scope`` key at all.
    The registration now carries the declaration (``Frame.transactional(scope=
    ...)``) and lands on the registered entry, which is exactly what the
    recorder holds at :meth:`Timeline.record_yield` (``_unguarded`` follows
    ``_revl_entry`` down to it), so the scope can be read from where the
    declaration is known instead of being re-derived from source text.

    A declaration is `{"caps": [...]}`; a source that declares nothing yields
    :data:`NO_DECLARED_CAPABILITIES`. The result is always a fresh dict, so a
    step can never mutate what an entry holds.
    """
    declared = getattr(entry, "scope", None)
    if isinstance(declared, dict) and declared:
        return dict(declared)
    return dict(NO_DECLARED_CAPABILITIES)


# ---------------------------------------------------------------------------
# one recorded step
# ---------------------------------------------------------------------------


class Step:
    """One entry in the recorded timeline.

    ``undone`` says *the inverse ran*, nothing more.  There is intentionally
    no ``restored`` field: the runtime does not know.
    """

    __slots__ = ("index", "kind", "label", "effect", "file", "lineno", "source",
                 "detail", "origin", "undo", "undone", "undone_by", "crossed",
                 "compensation", "note", "error", "scope", "undo_idempotent",
                 "inverse_op", "within", "wal_seq")

    def __init__(self, index: int, kind: str, label: str, effect: Optional[str],
                 origin: dict, file=None, lineno=None, source=None,
                 detail=None, note=None) -> None:
        self.index = index
        self.kind = kind
        self.label = label
        self.effect = effect
        self.origin = origin
        self.file = file
        self.lineno = lineno
        self.source = source
        self.detail = detail
        self.note = note
        self.undo: Optional[Callable] = None
        self.undone = False
        self.undone_by: Optional[str] = None
        # issue #1609: the required-service crossing this step was recorded
        # INSIDE (`_ENCLOSING`), as `{"seq", "component", "label"}`, or None.
        # A provider body's own emission made while answering a caller's
        # `emit svc.op(...)` is the same physical crossing the caller's record
        # already describes; recovery counts it there, once.
        #
        # Issue #2221: the ref also carries the recorder's PRIVATE `_timeline`
        # and `_step` (live objects, what `_record_emission_outcome` needs), so
        # it is projected down to the public keys here — a live `Timeline` must
        # never reach a record that is serialised. Issue #1889's `process`,
        # which names the caller process of a served crossing and is documented
        # in docs/crash-recovery.md, is public and stays.
        enclosing = _ENCLOSING.get()
        self.within: Optional[dict] = (
            {key: enclosing[key] for key in ("seq", "component", "label", "process")
             if key in enclosing}
            if enclosing is not None else None)
        # the WAL seq this step was written at, once it is (None without a WAL)
        self.wal_seq: Optional[int] = None
        self.crossed = False          # an emission the unwind stepped over
        self.compensation: Optional[int] = None  # index of its compensation
        # the `seq` of this step's `effect` record, once the WAL has it: what a
        # compensation's discharge descriptor names as the emission it offsets
        self.wal_seq: Optional[int] = None
        self.error: Optional[str] = None
        # item 250 (session branching): the recorded CAPABILITY SCOPE of a
        # boundary-crossing inverse, the axis the scope-gated fork rewind keys on
        # (docs/design/250-session-branching.md, Decision 2). A dict of the shape
        # `{"caps": [token, ...], "confined": bool, "sandbox": bool}` or None.
        # item 872: the RECORDER stamps this for every effect it classifies,
        # from the inverse's own registration (the emitter's declared
        # `witnessed[caps]` set, threaded through `Frame.transactional`), so a
        # scope of `{"caps": []}` means the source declared no boundary-crossing
        # capability and an ABSENT scope means nothing durable said — which
        # reads as crossing (see `scope_host_confined`). Annotation after
        # `record_yield` is only for a caller building steps by hand.
        self.scope: Optional[dict] = None
        # item 250 / item 309: whether the author DECLARED this inverse
        # idempotent-total. None = not declared (every pre-309 step); True =
        # declared idempotent (a mid-fork-crash re-run is a no-op); False =
        # declared non-idempotent, which the fork REFUSES to rewind past (Decision
        # 5). None never triggers the refusal, so byte-identity holds.
        self.undo_idempotent: Optional[bool] = None
        # An EXPLICIT, re-issuable inverse `{"receiver","method","args"}` a
        # self-describing disposer carried, or None for the ordinary closure
        # case. :func:`inverse_descriptor` reads it: with one, the WAL records a
        # call a fresh process can make; without, it records the honest
        # "closure over in-process memory". item 130 §4.9 is the first producer
        # — a stream subscription resumable from a DURABLE cursor, the one
        # reactive shape whose inverse names something that outlives the
        # process.
        self.inverse_op: Optional[dict] = None

    # -- properties --------------------------------------------------------

    @property
    def revertible(self) -> bool:
        """Does an inverse exist for this step?

        False for emissions (by definition), for the A1 boundary and for the
        drain hinge (nothing of the author's to undo).
        """
        return self.undo is not None and self.kind != KIND_HINGE

    @property
    def site(self) -> Optional[str]:
        if self.file is None:
            return None
        return f"{self.file}:{self.lineno}"

    def as_dict(self) -> dict:
        out = {
            "index": self.index,
            "kind": self.kind,
            "label": self.label,
            "effect": self.effect,
            "revertible": self.revertible,
            "site": self.site,
            "source": self.source,
            "origin": self.origin,
            "undone": self.undone,
        }
        if self.detail is not None:
            out["detail"] = self.detail
        if self.undone_by:
            out["undoneBy"] = self.undone_by
        if self.crossed:
            out["crossed"] = True
        if self.compensation is not None:
            out["compensatedBy"] = self.compensation
        if self.note:
            out["note"] = self.note
        if self.error:
            out["error"] = self.error
        if self.scope is not None:
            out["scope"] = self.scope
        if self.undo_idempotent is not None:
            out["undoIdempotent"] = self.undo_idempotent
        return out

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<step {self.index} {self.kind} {self.label!r}>"


# ---------------------------------------------------------------------------
# the timeline
# ---------------------------------------------------------------------------


#: Monotonic per-process activation counter (item 121 Slice 2). `component + gen`
#: cannot separate two concurrent activations of one component — `gen` is a
#: process-global RELOAD counter (`run.py`), not a per-activation id — so each
#: recorded activation takes the next ordinal here and the driver spells its
#: activation id `component#gN#aK`. This is the design's NEW CRITICAL
#: discriminator (docs/design/121-revl-trace.md §4 attack 3).
_ACTIVATION_ORDINALS = itertools.count(1)

#: Issue #2728: the name of the deterministic fault point between an effect
#: taking place and its record becoming durable. An ordinary effect's record is
#: appended in `Timeline._wal_append`, after the effect body has run and yielded
#: its inverse, so the world holds the effect while the log holds nothing. This
#: is the one window `revl recover` cannot report: there is no record to name,
#: invert or fence. The variable is unset on every production run; a test sets it
#: to a step label (or `any`) and the process exits 137 in `_wal_append` before
#: the append. `os._exit`, not a raise, so no `finally`/`atexit` hook can write
#: the record the crash is testing.
_CRASH_BEFORE_RECORD_ENV = "REVL_CRASH_BEFORE_RECORD"


def _crash_before_record(step: "Step") -> None:
    """Test-only crash point for the effect-to-record window (issue #2728).

    Matches the step's own label (`activation/effect`) or the effect label it
    was recorded under (`activation`), so a test can name the effect it means
    without spelling the suffix. An emission is excluded: its record is written
    BEFORE the host body runs, so a crash at its append is not this window."""
    if step.kind == KIND_EMISSION:
        return
    wanted = os.environ.get(_CRASH_BEFORE_RECORD_ENV)
    if not wanted:
        return
    if wanted not in ("any", step.label, step.effect):
        return
    os._exit(137)


class Timeline:
    """The recorded activation of one component, and the operations over it."""

    def __init__(self, component: str, sources: Optional[Sources] = None,
                 secrets: Optional["confidential.SecretIndex"] = None) -> None:
        self.component = component
        self.activation = next(_ACTIVATION_ORDINALS)
        self.sources = sources or Sources()
        # Which argument positions of a crossing this composition declared
        # `Secret[T]` (item 256 Slice 3, §7b). The recorder owns one index per
        # session and hands it to every timeline; a timeline built without one
        # (a hand-written test) declares nothing secret and records verbatim.
        self.secrets = secrets or confidential.SecretIndex()
        self.steps: list = []
        self.origin: dict = {"phase": "activation"}
        # id(disposer returned by ctx.provide) -> provision key
        self._provisions: dict = {}
        # (file, lineno) of a recorded emission -> its Step
        self._emission_sites: dict = {}
        # crash-recovery WAL sink (roadmap item 47): when attached, each
        # committed step is appended to a durable log as it commits. Opt-in and
        # additive — None here means the recorder behaves exactly as before.
        self._wal = None
        self._wal_ir: Optional[dict] = None

    # -- write-ahead log (roadmap item 47) ---------------------------------

    def attach_wal(self, wal: "WriteAheadLog", ir: Optional[dict] = None) -> None:
        """Persist each committed step to ``wal`` as it commits."""
        self._wal = wal
        self._wal_ir = ir

    def _wal_append(self, step: Step) -> None:
        if self._wal is not None:
            # issue #2728: the effect has run and yielded its inverse; this is
            # the last instant before its record is durable.
            _crash_before_record(step)
            step.wal_seq = self._wal.append_step(step, self.component)["seq"]

    def emission_for(self, compensation: Any, crossing: Optional[str] = None
                     ) -> Optional[Step]:
        """The recorded emission a compensation being registered offsets, or
        None. A named crossing is EXACT: the newest emission of that extern not
        yet paired with a compensation, because source adjacency can reach an
        unrelated unpaired emission on the line above (a compensation and its
        fire share a line at the seam). Without a name, by source adjacency, the
        rule `record_yield` has always used (the registration sits on the line
        after the emission), which is what a site-spelled compensation whose
        thunk lives beside the call gets. None when nothing matches: a crossing
        the recorder never saw (an emission in expression position) is left
        unpaired rather than paired with a neighbour, which would report the
        neighbour as offset."""
        if crossing is not None:
            for step in reversed(self.steps):
                if step.kind == KIND_EMISSION and step.compensation is None \
                        and (step.detail or {}).get("key") == crossing:
                    return step
            return None
        file, lineno = _code_site(_unguarded(compensation))
        if lineno:
            adjacent = self._emission_sites.get((file, lineno - 1))
            if adjacent is not None and adjacent.compensation is None:
                return adjacent
        return None

    # -- recording ---------------------------------------------------------

    def _add(self, kind: str, label: str, effect: Optional[str], **kwargs) -> Step:
        step = Step(len(self.steps), kind, label, effect, dict(self.origin), **kwargs)
        self.steps.append(step)
        return step

    def note_provision(self, key: str, disposer: Any) -> None:
        """``ctx.provide(key)`` returned ``disposer``; remember it by identity
        so the yield that follows can be named exactly."""
        try:
            self._provisions[id(disposer)] = key
        except TypeError:  # pragma: no cover — id() never raises, belt and braces
            pass

    def record_emission(self, key: str, method: Optional[str], args: tuple,
                        service: Optional[str], site: tuple) -> Step:
        """Record one boundary crossing.

        A `Secret[T]` receiver position is redacted HERE, at capture, not at each
        printer: what the caller declared it may disclose to the receiver it does
        not thereby authorise the recorder to keep. The raw value never enters
        the `Step`, so it is not in the WAL, not in `revl_timeline`, not in
        `revl_fork`'s report and not on `:bisect`'s stdout — every one of those
        renders this same already-redacted record (item 256 Slice 3, §7b)."""
        file, lineno = site
        secret = self.secrets.crossing(service=service, method=method, key=key,
                                       component=self.component)
        step = self._add(
            # item 414: a direct host-extern crossing has no receiver, so its
            # name is both its key and its method; it is printed once.
            KIND_EMISSION, key if method == key else f"{key}.{method}", None,
            file=file, lineno=lineno, source=self.sources.line(file, lineno),
            detail={"key": key, "method": method, "service": service,
                    "args": confidential.redact_args(args, secret, _describe)},
            note="an emission is a one-way boundary crossing: it has no inverse",
        )
        # item 121 Slice 2: if the emitter proved THESE arguments read a
        # validated completion's binding (`runtime.revl_produced_emit` set the
        # marker), stamp that completion's step index on the record. The marker
        # is CONSUMED, so exactly one crossing carries it; no bridge or no
        # marker means no `producedBy` — the edge is absent, never guessed.
        bridge = _model_trace()
        if bridge is not None:
            produced_by = bridge.revl_take_produced_by()
            if produced_by is not None:
                step.detail["producedBy"] = produced_by
        if file is not None:
            self._emission_sites[(file, lineno)] = step
        # item 242: mark the crossing at RECORD time. `validate_retry` brackets
        # the completion, so this fires inside `make_call` and the seam that
        # returns next binds its observation to THIS step — the fix for the
        # driver's newest-first walk attributing a model hop to a later crossing.
        # The same publication carries this crossing's STEP INDEX, the identity
        # the item-121 Slice 2 value-flow token holds, and (item 250 Slice 3a)
        # the durable sink for this crossing's `model-decision` record, so the
        # seam can append it without holding the WAL itself.
        _note_emission_index(self.component, step.index,
                             self._model_decision_sink(step))
        self._wal_append(step)
        return step

    def _model_decision_sink(self, step: "Step") -> Optional[Callable]:
        """Item 250 Slice 3a: the callable that appends `step`'s `model-decision`
        record to the attached WAL, or None when there is no WAL to append to.

        The sink checks `is_open` at WRITE time rather than at build time: the
        seam fires after `make_call` returns, and a WAL closed in between is
        treated as absent (the decision stays trace-only) instead of raising
        `ReplayError` out of a completion that already succeeded.

        Item 517 Slice 2 adds the two evidence members, both defaulted to None
        so the Slice-3a call site and every hand-built sink in the suite keep
        working unchanged. They reach `record_model_decision`, which omits an
        absent one entirely: a run that seals nothing writes the Slice-3a
        record byte for byte."""
        wal, component, index = self._wal, self.component, step.index
        if wal is None:
            return None

        def sink(llm: dict, outcome: str, evidence: Optional[dict] = None,
                 evidence_refused: Optional[dict] = None) -> None:
            if wal.is_open:
                wal.record_model_decision(component=component, step_index=index,
                                          llm=llm, outcome=outcome,
                                          evidence=evidence,
                                          evidence_refused=evidence_refused)
        return sink

    def record_yield(self, value: Any, effect_label: Optional[str],
                     emission: Optional[Step] = None) -> tuple:
        """Classify one yield out of a recorded effect generator.

        Returns ``(step, value_to_yield)``.  For anything with an inverse the
        value handed on to the runtime is a **once-only** wrapper, so a
        replayed inverse cannot be run a second time by the fiber's own
        teardown (and vice versa).
        """
        if value is None:
            step = self._add(KIND_BOUNDARY, _lbl(effect_label, "boundary"),
                             effect_label,
                             note="A1 iteration boundary — nothing accumulated")
            self._wal_append(step)
            return step, None

        if inspect.ismethod(value) and getattr(value, "__name__", "") == "begin":
            # `yield frame.begin` (item 247 second-pass): the Phase-2 post-unwind
            # hook, yielded as the body's FIRST step so it disposes LAST. It is
            # pure runtime scaffolding at the very bottom of the unwind stack with
            # no author meaning and no author inverse, so it is INVISIBLE to the
            # timeline and the WAL — recording it would prepend a spurious leading
            # step to every recorded body. The disposer is passed through
            # untouched so the runtime still installs it; step-back never needs
            # to see it (it drains Phase 2, which has no forward author step).
            return None, value

        if inspect.ismethod(value) and getattr(value, "__name__", "") == "drain":
            # `yield frame.drain`: the Frame's adopted-effect hinge.  Left
            # completely untouched — its ordering is load-bearing for R1 and
            # the adopted effects are already in this timeline individually.
            step = self._add(KIND_HINGE, _lbl(effect_label, "drain"), effect_label,
                             note="Frame.drain — runtime scaffolding, not an "
                                  "author step; step-back skips it")
            self._wal_append(step)
            return step, value

        # classify the disposer the author/runtime actually produced, not the
        # Phase-1 guard wrapped around it on the way out of the body
        # (`_unguarded`). Identity is load-bearing twice over here: it is how a
        # provision is named without guessing, and how a compensation is
        # matched to the emission one line above it.
        entry = _unguarded(value)
        key = self._provisions.pop(id(entry), None)
        file, lineno = _code_site(entry)
        source = self.sources.line(file, lineno)

        if key is not None:
            step = self._add(KIND_PROVISION, f"provide {key}", effect_label,
                             detail={"key": key},
                             note="the withdrawal inverse is runtime-derived (R5)")
        elif not callable(value):
            step = self._add(KIND_OPAQUE, _lbl(effect_label, "opaque"), effect_label,
                             detail={"repr": _describe(value)},
                             note="a non-callable disposer — the recorder cannot "
                                  "run it, so step-back will not claim to")
            self._wal_append(step)
            return step, value
        else:
            if emission is None:
                # a runtime compensation entry already names the emission it
                # offsets (issue #1369); an activation-body entry is yielded
                # as the `_Compensation` object, whose source line is not the
                # registration's, so adjacency alone never paired it
                emission = getattr(entry, "emission_step", None)
            if emission is None:
                emission = (self._emission_sites.get((file, lineno - 1))
                            if lineno else None)
            if emission is not None:
                step = self._add(
                    KIND_COMPENSATION, f"compensate {emission.label}", effect_label,
                    file=file, lineno=lineno, source=source,
                    detail={"for": emission.index},
                    note="compensation is not inversion (paper §6.1): it is a "
                         "second boundary crossing chosen to offset the first",
                )
                emission.compensation = step.index
            else:
                step = self._add(KIND_EFFECT, _lbl(effect_label, "effect"), effect_label,
                                 file=file, lineno=lineno, source=source)
                if file is None:
                    step.note = ("a disposer with no python code object — origin "
                                 "unknown to the recorder")
                # item 872: record what the source DECLARED about this effect's
                # capability scope, read from the registered inverse itself
                # rather than re-derived from source text (a witnessed step's
                # activation body is emitted into the transaction runtime, so it
                # has no code site to match: `file`/`lineno` above are None).
                # item 130 §4.9: a disposer that DESCRIBES ITSELF. A live host
                # listener is closure-only and its record says so; a
                # subscription resumable from a durable cursor can name a
                # re-issuable call and a referent that outlives the process, so
                # recovery can state it instead of reporting unreconstructible
                # residue. Asked of the registered inverse, exactly like the
                # scope below — nothing is inferred from source text, and a
                # disposer that describes nothing is untouched.
                durable = _durable_inverse(entry)
                if durable is not None:
                    step.detail = {"resource": durable["resource"]}
                    step.inverse_op = durable["op"]
                # Only KIND_EFFECT consults a scope (the fork rewind's
                # `_step_back_scoped` and the offline partition in
                # `revl.branch`), so this is the one kind that must state it.
                step.scope = _declared_scope(entry)

        step.undo = _once(step, value)
        self._wal_append(step)
        return step, step.undo

    # -- reading -----------------------------------------------------------

    def _bound(self, k: int) -> int:
        if not isinstance(k, int) or isinstance(k, bool):
            raise ReplayError(f"step index must be an integer (got {k!r})")
        if k < -1 or k >= len(self.steps):
            raise ReplayError(
                f"{self.component}: step {k} is out of range "
                f"(-1 .. {len(self.steps) - 1}; -1 means 'before every step')")
        return k

    def as_dict(self) -> dict:
        return {
            "component": self.component,
            "steps": [step.as_dict() for step in self.steps],
            "accumulated": [step.index for step in self._live()],
            "guarantee": GUARANTEE,
        }

    def _live(self) -> list:
        """The accumulator as it stands: steps whose inverse has not run,
        newest first — exactly the order a teardown would use."""
        return [s for s in reversed(self.steps) if s.revertible and not s.undone]

    def inspect(self, k: int) -> dict:
        """What the composition looks like at step ``k``."""
        k = self._bound(k)
        applied = [s for s in self.steps if s.index <= k]
        tail = [s for s in self.steps if s.index > k]
        provisions = [s for s in applied
                      if s.kind == KIND_PROVISION and not s.undone]
        withdrawn = [s for s in self.steps
                     if s.kind == KIND_PROVISION and s.undone]
        return {
            "component": self.component,
            "at": k,
            "atLabel": self.steps[k].label if k >= 0 else "(before activation)",
            "activeProvisions": _keys(provisions),
            "withdrawnProvisions": _keys(withdrawn),
            "accumulated": [s.as_dict() for s in self._live() if s.index <= k],
            "unwound": [s.as_dict() for s in self.steps
                        if s.undone and s.index > k],
            "aheadOfHere": [s.as_dict() for s in tail],
            "emissionsSoFar": [s.as_dict() for s in applied
                               if s.kind == KIND_EMISSION],
            "note": ("`accumulated` is the live accumulator at or below step k, "
                     "newest first. It reflects which inverses have run, not "
                     "what the application's state actually is."),
        }

    # -- bisecting ---------------------------------------------------------

    def bisect(self, predicate: str,
               scope: Optional[dict] = None) -> dict:
        """Binary-search the timeline for the FIRST step at which ``predicate``
        flips from the value it had before any step ran.

        ``predicate`` is a Python expression evaluated in the same scope
        :meth:`inspect` produces — every key of the ``inspect(k)`` view is a
        name in scope (``at``, ``atLabel``, ``activeProvisions``,
        ``withdrawnProvisions``, ``accumulated``, ``unwound``, ``aheadOfHere``,
        ``emissionsSoFar``, ``component``), plus ``step`` (the step dict at
        ``k``, or ``None`` at ``k == -1``).  ``scope`` adds further read-only
        names.

        The expression is interpreted by a whitelist evaluator
        (:func:`_eval_predicate`), never ``eval()``'d (issue #4459): names,
        constants, comparisons, arithmetic, subscripts, container literals,
        comprehensions, ``.get`` on dict rows, and calls to the whitelisted
        helpers only.  Attribute chains, lambdas, f-strings and dunder access
        are refused — restricting ``__builtins__`` alone was trivially
        bypassable through attribute access on literals.

        The search reconstructs the composition at a probe step with
        :meth:`inspect` — the same view :meth:`step_back` would restore state to
        — and never mutates the timeline, so it can run the probes in any order
        and reach the answer in ``ceil(log2(N)) + 2`` evaluations instead of
        ``N``.  It returns the found step's full record (who ran, what it
        touched, which realm) and, critically, the **verified/unverified**
        status of the effects on the path to it: bisect trusts the recorded
        inverses, and nothing here checks that an inverse actually restores
        state (that is roadmap item 26, `verified effect`, and it is not built),
        so today every effect on the path reads as *unverified*.

        Assumes, as ``git bisect`` does, that the predicate is **monotone** over
        the timeline — once flipped it stays flipped.  For a non-monotone
        predicate it still returns *a* flip boundary, but not provably the
        first; the report says so.
        """
        n = len(self.steps)
        probes: list = []

        def evaluate(k: int) -> bool:
            probes.append(k)
            view = self.inspect(k)
            names = dict(view)
            names["step"] = self.steps[k].as_dict() if k >= 0 else None
            if scope:
                for key, value in scope.items():
                    names.setdefault(key, value)
            try:
                tree = ast.parse(predicate, mode="eval")
                return bool(_eval_predicate(tree.body, names))
            except ReplayError:
                raise
            except Exception as exc:  # noqa: BLE001
                raise ReplayError(
                    f"bisect predicate {predicate!r} failed at step {k}: "
                    f"{type(exc).__name__}: {exc}") from None

        base = {
            "component": self.component,
            "predicate": predicate,
            "steps": n,
            "guarantee": GUARANTEE,
            "note": ("bisect reconstructs each probed step with `inspect` (the "
                     "state `step_back` would restore to) and never mutates the "
                     "timeline; it assumes the predicate is monotone over the "
                     "timeline, exactly as `git bisect` assumes good->bad is "
                     "monotone."),
        }

        if n == 0:
            return {**base, "flipped": False, "found": None, "evaluations": 0,
                    "reason": "the timeline is empty — nothing to bisect"}

        before = evaluate(-1)         # the value before any step ran
        after = evaluate(n - 1)       # the value once every step has run
        if after == before:
            return {**base, "flipped": False, "found": None,
                    "evaluations": len(probes),
                    "valueThroughout": before,
                    "reason": ("the predicate never flips: it is "
                               f"{before!r} before step 0 and still {before!r} "
                               "after the last step")}

        # invariant: predicate(lo) == before, predicate(hi) != before.
        lo, hi = -1, n - 1
        while hi - lo > 1:
            mid = (lo + hi) // 2
            if evaluate(mid) == before:
                lo = mid
            else:
                hi = mid

        step = self.steps[hi]
        return {
            **base,
            "flipped": True,
            "found": hi,
            "fromValue": before,
            "toValue": after,
            "evaluations": len(probes),
            "probes": probes,
            "reduction": f"{n} step(s) searched in {len(probes)} evaluation(s)",
            "step": step.as_dict(),
            "record": self._record(step),
            "at": self.inspect(hi),
            "verified": self._verified_path(hi),
        }

    def _record(self, step: Step) -> dict:
        """The 'who ran / what it touched / which realm' of one step."""
        origin = step.origin or {}
        phase = origin.get("phase")
        if phase == "call":
            who = (f"{origin.get('key')}.{origin.get('method')}"
                   f"({', '.join(repr(a) for a in origin.get('args') or [])})")
        elif phase == "repl":
            who = f"REPL: {origin.get('line')}"
        else:
            who = "activation body"
        return {
            "realm": self.component,
            "whoRan": who,
            "origin": origin,
            "touched": step.detail or {},
            "label": step.label,
            "kind": step.kind,
            "source": step.source,
            "site": step.site,
        }

    def _verified_path(self, k: int) -> dict:
        """The honest verification status of the effects on the path to ``k``.

        bisect trusts the recorded inverses.  Whether an inverse actually
        restores state — `verified effect`, roadmap item 26 — is not built, so
        a step carries no ``verified`` marker and every revertible effect on the
        path reads as unverified.  Written to light up on its own the day a
        step *does* carry that marker.
        """
        path = [s for s in self.steps if 0 <= s.index <= k and s.revertible]
        verified = [s for s in path if s.as_dict().get("verified") is True]
        return {
            "status": "verified" if path and len(verified) == len(path)
            else "unverified",
            "effectsOnPath": len(path),
            "verifiedOnPath": len(verified),
            "explanation": (
                "bisect trusts the recorded inverses. The state it bisects over "
                "is the one those inverses define at each step (what `inspect` "
                "reconstructs), not an independently checked state. `verified "
                "effect` (roadmap item 26) — which would confirm an inverse "
                "actually restores state — is not built, so every effect on the "
                "path to the found step reads as unverified. Whether the flip "
                "reflects true program state is the application's own "
                "equivalence, exactly the bound in docs/replay.md §4.1."),
        }

    # -- stepping back -----------------------------------------------------

    def annotate_step(self, index: int, *, scope: Optional[dict] = None,
                      undo_idempotent: Optional[bool] = None) -> "Step":
        """Attach the fork-relevant metadata (item 250) to an already-recorded
        step: its declared capability ``scope`` (Decision 2) and/or its
        ``undo_idempotent`` classification (item 309, Decision 5).

        Additive and out-of-band: ``record_yield`` classifies a step first; the
        recorder/runtime (or a test constructing a witnessed timeline) then names
        the scope here. The emitter is untouched, so a step carries a scope only
        when one is threaded in, and a step with no scope reads host-confined."""
        step = self.steps[self._bound(index)]
        if scope is not None:
            step.scope = scope
        if undo_idempotent is not None:
            step.undo_idempotent = undo_idempotent
        return step

    def _classify_tail(self, k: int) -> dict:
        """Partition the tail (steps > ``k``) into buckets that are mutually
        disjoint and provably TOTAL over all seven kinds (item 250, Decision 3).

        Read-only — it runs nothing, so both the enumerating ``partition_tail``
        and the performing ``_step_back_scoped`` share one classification. Steps
        are ordered newest-first (LIFO) within each bucket, the order a teardown
        (and the rewind) unwinds in."""
        buckets: dict = {name: [] for name in (
            "effects", "provisions", "crossed", "compensated",
            "wouldCross", "unrestored")}
        for step in reversed([s for s in self.steps if s.index > k]):
            kind = step.kind
            if kind == KIND_EMISSION:
                (buckets["compensated"] if step.compensation is not None
                 else buckets["crossed"]).append(step)
            elif kind == KIND_COMPENSATION:
                # a compensation is a second boundary crossing by its own recorder
                # note — outbound by definition, so it is always enumerated, never
                # fired, whatever its referent (Decision 2).
                buckets["wouldCross"].append(step)
            elif kind == KIND_PROVISION:
                # an R5 in-process withdrawal — host-confined by construction.
                buckets["provisions"].append(step)
            elif kind == KIND_EFFECT:
                (buckets["effects"] if scope_host_confined(step.scope)
                 else buckets["wouldCross"]).append(step)
            elif kind == KIND_OPAQUE:
                buckets["unrestored"].append(step)
            elif kind in (KIND_BOUNDARY, KIND_HINGE):
                continue                       # provably empty: no undo, no crossing
            else:
                buckets["unrestored"].append(step)   # a future kind stays covered
        return buckets

    def partition_tail(self, k: int) -> dict:
        """The honest fork partition of the tail as DATA, running nothing (item
        250, Decision 3). This is what ``Session.fork`` enumerates and hashes
        before any rewind touches the workspace."""
        k = self._bound(k)
        buckets = self._classify_tail(k)
        would = [_would_cross_entry(s) for s in buckets["wouldCross"]]
        return {
            "component": self.component,
            "at": k,
            "atLabel": self.steps[k].label if k >= 0 else "(before activation)",
            "inversesRan": [_scoped_entry(s) for s in buckets["effects"]],
            "provisionsWithdrawn": [_scoped_entry(s) for s in buckets["provisions"]],
            "emissionsCrossed": [_emission_entry(s) for s in buckets["crossed"]],
            "emissionsCompensated": [_emission_entry(s) for s in buckets["compensated"]],
            "wouldCrossOnRewind": would,
            "unrestored": [_unrestored_entry(s) for s in buckets["unrestored"]],
        }

    def fork_hazards(self, k: int) -> dict:
        """The Slice-1 fork REFUSAL inputs (item 250, Decision 3/5): the tail's
        `KIND_OPAQUE` steps (the recorder cannot restore them) and any
        host-confined inverse the rewind WOULD run that is declared
        non-idempotent (a mid-fork-crash re-run would double-apply it)."""
        k = self._bound(k)
        buckets = self._classify_tail(k)
        opaque = [_unrestored_entry(s) for s in buckets["unrestored"]
                  if s.kind == KIND_OPAQUE]
        non_idempotent = [_scoped_entry(s) for s in buckets["effects"]
                          if s.undo_idempotent is False]
        return {"opaque": opaque, "nonIdempotent": non_idempotent}

    async def step_back(self, k: int, force: bool = False,
                        compensate: bool = True) -> dict:
        """Unwind to step ``k`` by running inverses from the top down to ``k``.

        The component is left **live**, not torn down: nothing here disposes a
        fiber.  ``k == -1`` unwinds everything that was recorded.

        Refuses (``IrreversibleStep``) if the range contains an emission with
        no compensation, unless ``force=True``.

        ``compensate`` (item 250, Decision 2) selects the rewind mode. The
        default ``True`` is the pre-250 teardown-style unwind, BYTE-IDENTICAL for
        every existing caller and golden: it runs compensations and every
        non-emission inverse regardless of scope. ``compensate=False`` is the
        non-emitting SCOPE-GATED fork rewind: it runs an inverse ONLY when its
        recorded capability scope is provably host-confined, enumerates every
        outbound-scoped inverse and every compensation into ``wouldCrossOnRewind``
        without firing it, and never raises (the crossed set is enumerated, not
        refused). It keys the run/skip decision on recorded SCOPE, never on step
        KIND — the correction the adversarial review forced."""
        if not compensate:
            return await self._step_back_scoped(k)
        k = self._bound(k)
        tail = [s for s in self.steps if s.index > k]
        blocking = [s for s in tail
                    if s.kind == KIND_EMISSION and s.compensation is None
                    and not s.crossed]
        if blocking and not force:
            raise IrreversibleStep(
                f"{self.component}: stepping back to {k} crosses "
                f"{len(blocking)} uncompensated emission(s) "
                f"({', '.join(s.label for s in blocking)}). An emission cannot "
                f"be undone — declare a `compensate` for it (A5), or pass "
                f"force=true to unwind the rest anyway and be told what was "
                f"crossed.",
                [s.as_dict() for s in blocking])

        ran, compensated, crossed, offset, failed = [], [], [], [], []
        for step in reversed(tail):
            if step.kind == KIND_EMISSION:
                step.crossed = True
                # a compensated crossing is reported separately from a bare
                # one: both were crossed, but only one had anything at all
                # done about it, and conflating them would overstate the first
                # and understate the second
                (offset if step.compensation is not None else crossed).append(
                    step.as_dict())
                continue
            if step.kind in (KIND_BOUNDARY, KIND_HINGE) or step.undo is None:
                continue
            if step.undone:
                continue
            try:
                result = step.undo(_by="step_back")
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 — an unwind reports, never stops
                # G7 teardown is best-effort and keeps going; so does this, or
                # one bad inverse would strand the whole tail of the
                # accumulator.
                step.error = f"{type(exc).__name__}: {exc}"
                failed.append(step.as_dict())
                continue
            (compensated if step.kind == KIND_COMPENSATION else ran).append(
                step.as_dict())

        return {
            "component": self.component,
            "to": k,
            "toLabel": self.steps[k].label if k >= 0 else "(before activation)",
            "inversesRan": ran,
            "compensationsRan": compensated,
            "emissionsCompensated": offset,
            "emissionsCrossed": crossed,
            "failed": failed,
            "live": True,
            "guarantee": GUARANTEE,
            **({"warning":
                "compensation is not inversion (paper §6.1) — the crossings "
                "above were offset by a further boundary crossing, not undone"}
               if compensated else {}),
            **({"warning_emissions":
                f"{len(crossed)} emission(s) were crossed with no compensation. "
                "Those effects are still out in the world."} if crossed else {}),
        }

    async def _step_back_scoped(self, k: int) -> dict:
        """The non-emitting, SCOPE-GATED fork rewind (item 250, Decision 2/3).

        Walks the tail newest-first (LIFO, G7) exactly as the default unwind
        does, but runs an inverse ONLY when its recorded capability scope is
        provably host-confined; every outbound-scoped inverse and every
        compensation is enumerated in ``wouldCrossOnRewind`` and NEVER fired, so
        the rewind itself crosses no boundary. Emissions in the span are
        enumerated (crossed / compensated), `KIND_OPAQUE` and any future kind land
        in ``unrestored``, and `KIND_BOUNDARY`/`KIND_HINGE` are provably empty. It
        never raises: a fork enumerates the residue, it does not refuse the span.
        """
        k = self._bound(k)
        ran, provisions, crossed, offset, would, unrestored, failed = (
            [], [], [], [], [], [], [])
        for step in reversed([s for s in self.steps if s.index > k]):
            kind = step.kind
            if kind == KIND_EMISSION:
                step.crossed = True
                (offset if step.compensation is not None else crossed).append(
                    _emission_entry(step))
                continue
            if kind == KIND_COMPENSATION:
                would.append(_would_cross_entry(step))     # outbound by definition
                continue
            if kind in (KIND_BOUNDARY, KIND_HINGE):
                continue                                   # provably empty
            if kind == KIND_OPAQUE:
                unrestored.append(_unrestored_entry(step))
                continue
            if kind == KIND_PROVISION:
                host_confined = True                       # R5, host-confined
            elif kind == KIND_EFFECT:
                host_confined = scope_host_confined(step.scope)
            else:
                unrestored.append(_unrestored_entry(step))  # a future kind
                continue
            if not host_confined:
                would.append(_would_cross_entry(step))
                continue
            if step.undo is None or step.undone:
                continue                                   # nothing left to run
            try:
                result = step.undo(_by="fork")
                if inspect.isawaitable(result):
                    await result
            except Exception as exc:  # noqa: BLE001 — an unwind reports, never stops
                step.error = f"{type(exc).__name__}: {exc}"
                failed.append(_scoped_entry(step))
                continue
            (provisions if kind == KIND_PROVISION else ran).append(
                _scoped_entry(step))
        return {
            "component": self.component,
            "to": k,
            "toLabel": self.steps[k].label if k >= 0 else "(before activation)",
            "compensate": False,
            "inversesRan": ran,
            "provisionsWithdrawn": provisions,
            "emissionsCrossed": crossed,
            "emissionsCompensated": offset,
            "wouldCrossOnRewind": would,
            "unrestored": unrestored,
            "failed": failed,
            "live": True,
            "guarantee": GUARANTEE,
            **({"warning_emissions":
                f"{len(crossed)} emission(s) were crossed with no compensation. "
                "Those effects are still out in the world."} if crossed else {}),
        }

    # -- replaying forward -------------------------------------------------

    def forward_plan(self, k: int) -> dict:
        """What re-running the tail after step ``k`` would involve.

        Only work that entered the accumulator through a re-invocable unit can
        be re-run — a provided-service call (`phase: "call"`) or a REPL line
        (`phase: "repl"`).  Activation-body steps cannot: the emitted body is a
        single generator whose head cannot be skipped, so "replay step 4
        onwards" is not expressible.  For those the honest remedy is a reload
        (`revl_swap`), and this says so rather than pretending.
        """
        k = self._bound(k)
        tail = [s for s in self.steps
                if s.index > k and (s.undone or s.crossed)]
        replay, seen, blocked = [], set(), []
        for step in tail:
            origin = step.origin or {}
            phase = origin.get("phase")
            if phase == "call":
                entry = {"kind": "call", "key": origin.get("key"),
                         "method": origin.get("method"),
                         "args": origin.get("args") or []}
            elif phase == "repl":
                entry = {"kind": "repl", "line": origin.get("line")}
            else:
                blocked.append({
                    "step": step.index, "label": step.label,
                    "reason": "activation-body step — the component body is one "
                              "generator; its tail cannot be re-entered without "
                              "re-running its head. Reload the component instead.",
                })
                continue
            token = repr(sorted(entry.items(), key=lambda kv: kv[0]))
            if token in seen:
                continue
            seen.add(token)
            replay.append(entry)
        return {
            "component": self.component,
            "from": k,
            "replay": replay,
            "notReplayable": blocked,
            "note": ("replaying re-executes the original invocations; it does "
                     "not restore the state they produced the first time"),
        }


def _keys(steps: list) -> list:
    return sorted(k for k in ((s.detail or {}).get("key") for s in steps)
                  if k is not None)


# ---------------------------------------------------------------------------
# fork-partition entry shapes (item 250, Decision 3). Compact and stable — the
# `compensate=False` report is pinned by a golden, so these are the schema.
# ---------------------------------------------------------------------------


def _scoped_entry(step: Step) -> dict:
    """A rewound host-confined inverse (`inversesRan` / `provisionsWithdrawn`)."""
    return {"index": step.index, "kind": step.kind, "label": step.label,
            "site": step.site, "scope": step.scope}


def _emission_entry(step: Step) -> dict:
    """A crossed emission (`emissionsCrossed` / `emissionsCompensated`), verbatim
    from its recorded detail so the residue names exactly what left the process.
    A compensated crossing additionally carries the (unfired) compensation."""
    detail = step.detail or {}
    entry = {
        "index": step.index,
        "key": detail.get("key"),
        "method": detail.get("method"),
        "service": detail.get("service"),
        "args": detail.get("args"),
        "site": step.site,
    }
    # item 121 Slice 2: the step index of the validated model completion whose
    # binding this crossing's arguments read (the emitter's static value-flow
    # fact plus the seam's fiber-local token). Present only when both held; the
    # driver resolves it to a trace seq and back-patches the model hop.
    if detail.get("producedBy") is not None:
        entry["producedBy"] = detail["producedBy"]
    if step.compensation is not None:
        entry["compensation"] = step.compensation   # a step index, unfired
    return entry


def _would_cross_entry(step: Step) -> dict:
    """An inverse the rewind refuses to fire because its scope crosses the
    boundary (`wouldCrossOnRewind`): an outbound-scoped witnessed inverse or a
    compensation. A compensation also carries `for` (its referent emission
    index), which surfaces an ORPHAN compensation whose referent lies below k."""
    entry = {"index": step.index, "kind": step.kind, "label": step.label,
             "scope": step.scope, "site": step.site}
    if step.kind == KIND_COMPENSATION:
        entry["for"] = (step.detail or {}).get("for")
    return entry


def _unrestored_entry(step: Step) -> dict:
    """A step the recorder cannot restore (`unrestored`): `KIND_OPAQUE` with its
    recorded repr, plus any future kind (totality). Slice 1 refuses a fork whose
    tail holds a `KIND_OPAQUE` step, so this stays present for future kinds."""
    return {"index": step.index, "kind": step.kind, "label": step.label,
            "repr": (step.detail or {}).get("repr")}


def _lbl(effect_label: Optional[str], what: str) -> str:
    return f"{effect_label or '?'}/{what}"


def _once(step: Step, fn: Callable) -> Callable:
    """A once-only inverse, shared between the fiber and the replay engine.

    Both the runtime's own teardown and :meth:`Timeline.step_back` hold this
    exact function, so whichever runs first wins and the other is a no-op —
    which is what keeps a replayed `store.drop()` from becoming a
    use-after-free when the session later unloads.
    """

    def undo(*args, _by: str = "runtime", **kwargs):
        if step.undone:
            return None
        step.undone = True
        step.undone_by = _by
        return fn(*args, **kwargs)

    undo.__name__ = getattr(fn, "__name__", "undo")
    undo.__doc__ = getattr(fn, "__doc__", None)
    return undo


def _describe(value: Any) -> Any:
    """Render one value for a record — the single funnel every recorded payload
    passes through.

    A value a declared `Secret[T]` marking already identified as confidential is
    replaced by the placeholder wherever it turns up, nested containers included
    (item 256 Slice 3, §7b). That is an exact-value match against what a marking
    redacted earlier in this process, not a heuristic: an ordinary argument is
    still described verbatim. Delegates to `confidential.redact_value`, the
    same recursive funnel `runtime.py` routes a validation fault's response
    through (item 416c) — one scrub, not a copy of it per file."""
    return confidential.redact_value(value)


# ---------------------------------------------------------------------------
# the recording context
# ---------------------------------------------------------------------------


class _ServiceProxy:
    """A required service, with its `emission` operations recorded.

    Which operations those are comes from the compiler (the IR's `emission`
    flag), not from a guess — that is the same trust direction
    `revl mcp` uses to derive MCP annotations.
    """

    __slots__ = ("_target", "_timeline", "_key", "_service", "_emissions")

    def __init__(self, target, timeline: Timeline, key: str,
                 service: Optional[str], emissions: set) -> None:
        object.__setattr__(self, "_target", target)
        object.__setattr__(self, "_timeline", timeline)
        object.__setattr__(self, "_key", key)
        object.__setattr__(self, "_service", service)
        object.__setattr__(self, "_emissions", emissions)

    def __getattr__(self, name: str):
        attr = getattr(self._target, name)
        if name not in self._emissions or not callable(attr):
            return attr
        timeline, key, service = self._timeline, self._key, self._service

        def emission(*args, **kwargs):
            frame = sys._getframe(1)
            # item 121 Slice 2: a crossing the emitter marked as reading a
            # validated completion's binding is fired THROUGH
            # `runtime.revl_produced_emit`, which declares itself transparent.
            # Skip its frame so the recorded site stays the emitted module's own
            # line — the compensation adjacency rule (module docstring, rule 2)
            # and `_emission_sites` both key on it.
            while frame is not None and \
                    "_revl_transparent_frame" in frame.f_code.co_varnames:
                frame = frame.f_back
            step = timeline.record_emission(
                key, name, args, service,
                (frame.f_code.co_filename, frame.f_lineno)
                if frame is not None else (None, None))
            # item 250 Slice 3b: under exact replay a model completion's own
            # crossing is answered from its recorded `model-decision` record
            # and the host is never called; every other crossing runs.
            served = _replay_serve(timeline.component, step.index)
            if served is not None:
                _record_emission_outcome(_crossing_ref(timeline, step),
                                         "emission-complete")
                return served[0]
            return _call_within(_crossing_ref(timeline, step), attr, args, kwargs)

        return emission

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<recording {self._key}: {self._service}>"


#: issue #1609: the required-service crossing being answered right now. Set by
#: `_ServiceProxy` around the provider's method, so a step the provider records
#: while answering it carries `within` (see `Step.within`). A ContextVar, so an
#: `async fn` operation awaited later still sees the crossing it belongs to.
_ENCLOSING: "contextvars.ContextVar[Optional[dict]]" = contextvars.ContextVar(
    "revl_enclosing_crossing", default=None)


def _crossing_ref(timeline: "Timeline", step: Step) -> dict:
    return {"seq": step.wal_seq, "component": timeline.component, "label": step.label,
            "_timeline": timeline, "_step": step}


def _record_emission_outcome(ref: dict, outcome: str,
                             error: Optional[BaseException] = None,
                             observed: Optional[dict] = None) -> None:
    """Persist the outcome of a plain emission without changing its seq.

    `observed` is the runtime meter's counts (`calls`, `bytes`, `elapsed`) for
    a declared-ceiling crossing (issue #2688). It rides the record as `ceiling`,
    next to the static spelling the audit document carries, so the WAL says
    what the run actually spent. Absent for an undeclared crossing, so every
    pre-#2688 record stays byte-identical."""
    timeline = ref.get("_timeline")
    step = ref.get("_step")
    wal = getattr(timeline, "_wal", None)
    if wal is None or step is None or step.wal_seq is None:
        return
    detail = None
    if error is not None:
        # issue #3142: a host error's text is free-form and may QUOTE a
        # registered `Secret[T]` value inside a longer sentence (a client
        # library that puts the URL, header or credential into its message).
        # `_describe` matches the whole value, so on its own it saw nothing in
        # "upstream rejected credential <v>"; `redact_text` is the text funnel
        # that matches the value inside that sentence. Both match exact
        # registered values, never a pattern, so an ordinary diagnostic is
        # recorded verbatim.
        # A provider error offers `record_message`: its status and a short
        # fixed reason, without the provider's own error body, which may echo
        # the credential in a form no redaction recognises (2026-11-07
        # review). The console keeps the redacted body; the WAL does not.
        recorded = getattr(error, "record_message", None)
        if not isinstance(recorded, str):
            recorded = str(error)
        message = confidential.redact_text(_describe(recorded))
        detail = {"type": type(error).__name__, "message": message}
        # A ceiling fault carries the token, kind, limit and observed count;
        # name them individually so a reader does not parse the message.
        for field in ("capability", "kind", "limit", "observed"):
            value = getattr(error, field, None)
            if value is not None:
                detail[field] = value
    wal.record_emission_outcome(step.wal_seq, outcome, detail=detail,
                                ceiling=observed)


def _call_within(ref: dict, fn: Callable, args: tuple, kwargs: dict) -> Any:
    """``fn(*args, **kwargs)`` with ``ref`` as the enclosing crossing
    (`_ENCLOSING`), for the synchronous body and, when it returns an awaitable,
    for the awaited one (`_await_within`). Journals the crossing's completion or
    failure once the body, or the awaited result, settles."""
    token = _ENCLOSING.set(ref)
    try:
        result = fn(*args, **kwargs)
    except BaseException as error:
        _record_emission_outcome(ref, "emission-failed", error)
        raise
    finally:
        _ENCLOSING.reset(token)
    if inspect.isawaitable(result):
        return _await_within(ref, result)
    _record_emission_outcome(ref, "emission-complete")
    return result


async def _await_within(ref: dict, awaitable: Any) -> Any:
    token = _ENCLOSING.set(ref)
    try:
        result = await awaitable
    except BaseException as error:
        _record_emission_outcome(ref, "emission-failed", error)
        raise
    finally:
        _ENCLOSING.reset(token)
    _record_emission_outcome(ref, "emission-complete")
    return result


class _SpawnRecorder:
    """A recording wrapper around a runtime ``SpawnHandle``.

    Everything delegates to the real handle (``dispose``, the hot-swap
    ``capture_state``/``restore_state`` surface, ``component``); ONLY ``get(key)``
    is intercepted. When the provision at ``key`` publishes ``emission`` methods,
    ``get`` returns a :class:`_ServiceProxy` bound to the SPAWNER's timeline, so a
    ``emit s.inner.method()`` crossing records a WAL step exactly as a required
    service does. Without this, a provision reached off a spawn handle came back
    unwrapped and its emissions were invisible to the crash-recovery no-residue
    proof and the erase-report overlay.

    The registry (``_remember_instance``) still holds the REAL handle, and this
    wrapper forwards ``dispose``/state to it, so teardown identity and live
    instance enumeration are unchanged.
    """

    __slots__ = ("_handle", "_timeline", "_ir", "_services")

    def __init__(self, handle, timeline: Timeline, ir: dict, services: dict) -> None:
        object.__setattr__(self, "_handle", handle)
        object.__setattr__(self, "_timeline", timeline)
        object.__setattr__(self, "_ir", ir or {})
        object.__setattr__(self, "_services", services or {})

    def get(self, key: str):
        value = self._handle.get(key)
        if value is None:
            return value
        service = self._service_for(key)
        if service is None:
            return value
        methods = ((self._services.get(service) or {}).get("methods") or {})
        emissions = {m for m, spec in methods.items() if (spec or {}).get("emission")}
        if not emissions:
            return value
        return _ServiceProxy(value, self._timeline, key, service, emissions)

    def _service_for(self, key: str) -> Optional[str]:
        component = getattr(self._handle, "component", None)
        for comp in (self._ir.get("components") or []):
            if comp.get("name") == component:
                return (comp.get("provides") or {}).get(key)
        return None

    def __getattr__(self, name: str):
        # everything that is not `get` is the real handle's own surface
        # (dispose, capture_state, restore_state, component, ...).
        return getattr(object.__getattribute__(self, "_handle"), name)

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<recording spawn {getattr(self._handle, 'component', '?')}>"


# The recorder observes an emission where the crossing is routed through a seam
# it wraps: a required service (`_ServiceProxy` off the recording context), a
# spawn-handle provision (`_SpawnRecorder.get`) or a DIRECT free host extern
# emission (`_revl_record_extern` below, item 414). The first two arrive through
# the emitted code's OWN attribute access; a free extern has no receiver to route
# it, so it arrives through `runtime.revl_extern_emit`, which the emitter emits
# for exactly the fire expressions it classified as a host-extern crossing. The
# recorder still cannot see such a call on its own, and does not try to: this
# seam exists only because the emitter routes the crossing to it.


class _RecordingContext:
    """Delegates everything to the real cordis context, recording the
    accumulator events on the way through.

    Only the *emitted component body* ever sees this object; every call is
    forwarded to the real bound method, so cordis itself only ever operates on
    its own `Context`.
    """

    def __init__(self, ctx, timeline: Timeline, requires: dict,
                 services: dict, ir: Optional[dict] = None) -> None:
        object.__setattr__(self, "_revl_ctx", ctx)
        object.__setattr__(self, "_revl_timeline", timeline)
        object.__setattr__(self, "_revl_requires", dict(requires or {}))
        object.__setattr__(self, "_revl_services", services or {})
        object.__setattr__(self, "_revl_ir", ir or {})

    # -- recorded surface --------------------------------------------------

    def _revl_record_spawn(self, handle):
        """Wrap a spawn handle so an emission reached through it
        (``emit s.inner.method()``) records on THIS component's timeline, exactly
        as a required-service emission does.

        The runtime's :func:`runtime.spawn` calls this when a recording context is
        threaded through the spawn (the hook is absent on the real cordis
        ``Context``, so an un-instrumented activation is untouched). This is the
        runtime counterpart to the static spawn-fold: the spawner is the one doing
        the crossing, so the crossing is recorded against the spawner, the same
        seam the static approval fold was taught to see.
        """
        return _SpawnRecorder(
            handle,
            object.__getattribute__(self, "_revl_timeline"),
            object.__getattribute__(self, "_revl_ir"),
            object.__getattribute__(self, "_revl_services"))

    def _revl_record_extern_outcome(self, step: Optional[Step], outcome: str,
                                    error: Optional[BaseException] = None,
                                    observed: Optional[dict] = None) -> None:
        timeline = object.__getattribute__(self, "_revl_timeline")
        _record_emission_outcome({"_timeline": timeline, "_step": step},
                                 outcome, error, observed=observed)

    def _revl_record_extern(self, name: str, args: tuple) -> Step:
        """Record a DIRECT free host-extern emission (`emit announce(msg)`, a
        kind-3/4 crossing) on THIS component's timeline (item 414).

        The runtime's :func:`runtime.revl_extern_emit` calls this when the emitted
        body fires such a crossing, the runtime counterpart to the static
        approval fold: without it the WAL carried no `KIND_EMISSION` step for a
        crossing that has no inverse, so a recovery verdict over the timeline came
        back false-clean. The hook is absent on the real cordis ``Context``, so an
        un-instrumented activation is untouched, exactly as `_revl_record_spawn`
        is.

        The emitter routes ONLY the fires it classified as a host-extern crossing
        here, so the crossings that were already recorded are not recorded twice:
        a required-service emission and a spawn-provision emission both reach the
        timeline through :class:`_ServiceProxy`, and a crossing that ALSO carries
        an approval edge is still one crossing, recorded once.

        `service` is empty because the crossing has no receiver service - the
        caller's own declaration is what made the extern a host emission. The
        extern name is both the key and the method, which is all the record can
        honestly say, and the site is derived from the frame that fired it, the
        same way `_ServiceProxy` derives it, so the record points at the emitted
        line.
        """
        frame = sys._getframe(1)
        while frame is not None and \
                "_revl_transparent_frame" in frame.f_code.co_varnames:
            frame = frame.f_back
        return object.__getattribute__(self, "_revl_timeline").record_emission(
            name, name, tuple(args), None,
            (frame.f_code.co_filename, frame.f_lineno)
            if frame is not None else (None, None))

    def effect(self, fn, *args, **kwargs):
        label = args[0] if args else kwargs.get("label")
        wrapped = _wrap_generator(fn, self._revl_timeline,
                                  label if isinstance(label, str) else None)
        return self._revl_ctx.effect(wrapped, *args, **kwargs)

    def provide(self, key, *args, **kwargs):
        disposer = self._revl_ctx.provide(key, *args, **kwargs)
        self._revl_timeline.note_provision(key, disposer)
        return disposer

    # -- transparent delegation -------------------------------------------

    def __getattr__(self, name: str):
        value = getattr(object.__getattribute__(self, "_revl_ctx"), name)
        requires = object.__getattribute__(self, "_revl_requires")
        if name not in requires or value is None:
            return value
        service = requires[name]
        methods = ((object.__getattribute__(self, "_revl_services")
                    .get(service) or {}).get("methods") or {})
        emissions = {m for m, spec in methods.items() if (spec or {}).get("emission")}
        if not emissions:
            return value
        return _ServiceProxy(value, object.__getattribute__(self, "_revl_timeline"),
                             name, service, emissions)

    def __setattr__(self, name: str, value: Any) -> None:  # pragma: no cover
        setattr(object.__getattribute__(self, "_revl_ctx"), name, value)

    def __repr__(self) -> str:  # pragma: no cover — debugging aid
        return f"<recording ctx for {self._revl_timeline.component}>"


def _wrap_generator(fn, timeline: Timeline, label: Optional[str]):
    """Wrap an effect's generator function so each yield is recorded.

    Sync and async generator functions are wrapped as the *same* kind of
    function they were, and the inner generator is explicitly closed, so the
    A1 divert semantics (a close during an await skips the later steps) are
    unchanged.  Anything that is not a generator function is passed through
    untouched — the recorder does not understand it, so it does not pretend to.
    """
    if inspect.isasyncgenfunction(fn):

        async def recorded_async():
            inner = fn()
            try:
                async for value in inner:
                    _step, out = timeline.record_yield(value, label)
                    yield out
            finally:
                await inner.aclose()

        return recorded_async

    if inspect.isgeneratorfunction(fn):

        def recorded():
            inner = fn()
            try:
                for value in inner:
                    _step, out = timeline.record_yield(value, label)
                    yield out
            finally:
                inner.close()

        return recorded

    return fn


# ---------------------------------------------------------------------------
# the recorder
# ---------------------------------------------------------------------------


class Recorder:
    """Installs recording over an emitted module, and owns the timelines.

    One recorder spans a session; a swap re-instruments and starts fresh
    timelines for the new generation.
    """

    def __init__(self, ir: Optional[dict] = None) -> None:
        self.sources = Sources()
        self.timelines: dict = {}
        self._ir = ir or {}
        self._origin: dict = {"phase": "activation"}
        self.wal: Optional[WriteAheadLog] = None  # crash-recovery WAL (item 47)
        # issue #2757: the receipt writer's observer, carried across a WAL that
        # is opened or replaced (a `--watch` reload) so no generation's crossings
        # go unaccounted. None means no receipts were asked for.
        self._wal_observer: Optional[Callable] = None
        # item 256 Slice 3: the declared `Secret[T]` surface of this composition,
        # read off the IR's lowering-time marking. Rebuilt whenever the IR is
        # replaced (a swap re-instruments against a new generation).
        self.secrets = confidential.SecretIndex(self._ir)

    # -- setup -------------------------------------------------------------

    def register_source(self, filename: str, text: str) -> None:
        self.sources.register(filename, text)

    def instrument(self, module, ir: Optional[dict] = None) -> list:
        """Replace each component's ``apply`` with a recording one.

        The component dict is *copied*, never mutated, so an un-instrumented
        reference to the same emitted module keeps working.
        """
        if ir is not None:
            self._ir = ir
            self.secrets = confidential.SecretIndex(self._ir)
        services = self._ir.get("services") or {}
        names = []
        for comp in self._ir.get("components") or []:
            name = comp.get("name")
            plugin = getattr(module, name, None)
            if not isinstance(plugin, dict) or not callable(plugin.get("apply")):
                continue
            setattr(module, name,
                    dict(plugin, apply=self._wrap_apply(
                        name, plugin["apply"], comp.get("requires") or {}, services,
                        plugin.get("Config"))))
            names.append(name)
        return names

    def _wrap_apply(self, name: str, apply, requires: dict, services: dict,
                    config_schema=None):
        recorder = self

        def recording_apply(ctx, config):
            timeline = Timeline(name, recorder.sources, recorder.secrets)
            timeline.origin = dict(recorder._origin)
            if recorder.wal is not None:
                timeline.attach_wal(recorder.wal, recorder._ir)
            recorder.timelines[name] = timeline
            # The emitted apply no longer resolves config itself: the schema
            # rides on the plugin dict as 'Config' and cordis-py's
            # resolve_config runs before apply (fork commit 1c5e6f1). The
            # replay harness calls apply directly, so it applies the same
            # resolution here to keep the recorded body faithful.
            if config_schema is not None:
                config = config_schema.resolve(config)
            return apply(_RecordingContext(ctx, timeline, requires, services,
                                           recorder._ir), config)

        recording_apply.__name__ = getattr(apply, "__name__", "apply")
        recording_apply.__doc__ = getattr(apply, "__doc__", None)
        return recording_apply

    # -- origin tagging ----------------------------------------------------

    def set_origin(self, origin: dict) -> None:
        """Tag everything recorded from now on with where it came from.

        The session sets this around a provided-service call, which is what
        makes forward replay expressible: a call is a re-invocable unit, an
        activation-body step is not.

        The origin rides into the WAL on every step it tags and is rendered as
        `whoRan` by `:bisect`, so a `Secret[T]` argument of the CALLED operation
        is redacted here, at capture, on the same footing as an emission's
        (item 256 Slice 3, §7b).
        """
        origin = dict(origin)
        args = origin.get("args")
        if isinstance(args, (list, tuple)):
            secret = self.secrets.crossing(method=origin.get("method"),
                                           key=origin.get("key"))
            origin["args"] = confidential.redact_args(args, secret, _describe)
        self._origin = dict(origin)
        for timeline in self.timelines.values():
            timeline.origin = dict(origin)

    def activation_origin(self) -> None:
        self.set_origin({"phase": "activation"})

    # -- crash-recovery WAL (roadmap item 47) ------------------------------

    def open_wal(self, path: str, generation: Optional[int] = None, *,
                 allow_unsynced: bool = False) -> "WriteAheadLog":
        """Open a durable write-ahead log; every step recorded from now on is
        appended to it as it commits.

        A timeline binds the WAL at ACTIVATION (`_wrap_apply` attaches
        `recorder.wal` as it builds the timeline), so opening a log after a
        component is already live must REBIND every live timeline onto it. Two
        defects live in not doing that:

          * a log opened AFTER activation (item 250's `fork_confirm`, a policy
            session's approval log) received no step records at all — the
            timelines were built when `recorder.wal` was still None, so
            `_wal_append` was a silent no-op and the log was durable in name
            only;
          * REPLACING a log left every live timeline bound to the one just
            CLOSED, so the next committed step raised "write-ahead log is not
            open" from inside the crossing — a failure after the gate had
            decided, with the effect already in flight, which is the worst place
            to discover it.

        This is the single point where `self.wal` changes, so rebinding here is
        what keeps every caller from having to remember."""
        if self.wal is not None:  # a prior generation's log (e.g. --watch reload)
            self.wal.close()
        self.wal = WriteAheadLog(path, self._ir, generation,
                                 allow_unsynced=allow_unsynced)
        # attach BEFORE open(): the header and generation records `open()` writes
        # name the composition a receipt's bundle digest comes from
        self.wal.attach_observer(self._wal_observer)
        self.wal.open()
        for timeline in self.timelines.values():
            timeline.attach_wal(self.wal, self._ir)
        return self.wal

    def engage_receipts(self, observer: "Optional[Callable]") -> None:
        """Hand every record the run's WAL makes durable to ``observer`` (issue
        #2757), or with None stop. Opt-in: a run that never engages writes what
        it wrote before. Call it BEFORE :meth:`open_wal` so the log's own header
        is observed; called after, it covers the records from here on, and the
        observer must treat the missing header as a missing bundle digest."""
        self._wal_observer = observer
        if self.wal is not None:
            self.wal.attach_observer(observer)

    def commit_wal(self, components: Optional[list] = None) -> None:
        """Mark activation complete WITHOUT closing the WAL. The marker's
        presence is what a restart reads as roll-forward vs roll-back — but the
        log stays OPEN for the rest of the run, so steady-state crossings
        (emissions and acquires committed AFTER activation) are appended as they
        commit and are durable too. A `kill -9` in steady state is then visible
        to `revl recover`, not silently invisible behind a log closed at
        activation-complete (issue #536). The run closes the log at teardown via
        :meth:`close_wal`."""
        if self.wal is not None:
            self.wal.commit_activation(components)

    def close_wal(self, *, clean: bool = False) -> None:
        """Close the run's WAL at teardown (issue #536). Because the log is now
        held open across the whole run, this is the single point that closes it,
        once, at the end. ``clean`` stamps the terminal ``run-complete`` marker
        whose ABSENCE is what tells a steady-state crash (post-activation
        crossings orphaned) from an orderly shutdown (those crossings were the
        program's intended, fully-accounted work). Idempotent; a run with no WAL
        is a no-op."""
        if self.wal is not None:
            if clean and self.wal.is_open:
                self.wal.commit_run()
            self.wal.close()

    # -- reading -----------------------------------------------------------

    def timeline(self, component: Optional[str] = None) -> Timeline:
        if component is None:
            if len(self.timelines) == 1:
                return next(iter(self.timelines.values()))
            raise ReplayError(
                "name a component — this composition recorded "
                f"{', '.join(sorted(self.timelines)) or 'nothing'}")
        try:
            return self.timelines[component]
        except KeyError:
            raise ReplayError(
                f"no recorded timeline for {component!r} "
                f"(recorded: {', '.join(sorted(self.timelines)) or 'none'})") from None

    def as_dict(self) -> dict:
        return {
            "components": [t.as_dict() for t in self.timelines.values()],
            "guarantee": GUARANTEE,
        }


# ---------------------------------------------------------------------------
# crash recovery: the accumulator as a write-ahead log (roadmap item 47)
# ---------------------------------------------------------------------------
#
# The accumulator already IS a write-ahead log: an ordered list of effects,
# each paired with the inverse that undoes it.  Held in process memory, it dies
# with the process — a `kill -9` mid-activation orphans whatever external state
# the half-run activation already touched, with no record of it.  This persists
# the accumulator, effect by effect *as each commits*, to a durable append-only
# log so a restart can prove its way back.
#
# The honest analysis is the design (docs/crash-recovery.md).  After a crash
# the process memory is gone, so an inverse that closes over an in-process
# object (a Map handle, a fiber's provision registry) is a no-op — there is
# nothing left for it to act on.  What the WAL's cargo really is, therefore, is
# **boundary state**: the crossings whose referent outlives the process.  Two
# kinds, both already classified by the frontend and the recorder:
#
#   * an **emission** already left the process (a row written, a message sent).
#     Its record carries whether it was crossed *bare* or with a *compensation*
#     declared for it (A5).
#   * an **acquire** whose returned resource outlives the process (a file on
#     disk persists; a socket died with the process).  The `extern acquire`
#     classification, and the resource type it returns, is what the WAL reads to
#     tell these apart.
#
# This forces one language-level requirement worth stating plainly: an inverse
# that must run *after* a restart has to be reconstructible **from a
# description** — a named boundary operation plus its captured concrete
# arguments — and NOT from a closure, because the closure's captured world no
# longer exists.  :func:`inverse_descriptor` marks each record accordingly, and
# where an inverse is only a closure it says so honestly rather than pretending
# a dead lambda can be re-run.

WAL_VERSION = 1

#: The versions this reader understands. Kept in step with :mod:`revl.wal`'s
#: ``SUPPORTED_WAL_VERSIONS`` (item 413); the agreement test pins the readers.
SUPPORTED_WAL_VERSIONS = frozenset({WAL_VERSION})

#: The single sentence recovery is allowed to claim.  Deliberately narrow, in
#: the same spirit as :data:`GUARANTEE`.
WAL_GUARANTEE = (
    "the WAL records each committed effect's step identity, boundary "
    "classification and inverse DESCRIPTOR (not its closure). On restart, "
    "recovery runs the reconstructible boundary inverses newest-first (LIFO); "
    "in-process inverses are moot (their captured memory died with the "
    "process) and closure-only boundary inverses are reported as residue, "
    "never silently claimed to have run."
)

# how the WAL classifies a step's referent lifetime relative to the process
REFERENT_PROCESS_CROSSING = "process-crossing"   # an emission — already left
REFERENT_OUTLIVES = "outlives-process"           # a file, a durable handle
REFERENT_IN_PROCESS = "in-process"               # a Map, a registry — dies with us
REFERENT_UNKNOWN = "unknown"                      # cannot be told; must be proven

#: The record kinds of the multi-party decision graph (roadmap item 471), the
#: closed set :meth:`WriteAheadLog.record_quorum_event` accepts. Reading them is
#: the audit's job and needs no reader: they are consent facts, so a recovery
#: pass skips them exactly as it skips ``approval-granted``.
_QUORUM_RECORDS = frozenset({
    "quorum-open",       # the question entered voting
    "quorum-vote",       # one counted vote
    "quorum-refused",    # a vote or attempt that was NOT counted, with its reason
    "quorum-satisfied",  # the decision that admits (by votes, or by override)
    "quorum-denied",     # the decision that refuses
    "quorum-expired",    # the deadline passed undecided
    "quorum-escalated",  # the question was handed up
    "quorum-revoked",    # the request or a vote was withdrawn
    "quorum-override",   # an emergency override closed it, as ITSELF, not as votes
})

#: A coarse, *stated* policy mapping an acquired resource's type name to whether
#: its referent outlives the process.  The language cannot know this in general
#: (that is the honest bound — docs/crash-recovery.md §"boundary is the cargo");
#: the policy is a host concern, defaulting to "unknown, therefore prove it".
_OUTLIVES_HINTS = {
    # item 130 §4.9: a durable `Cursor` is a position in a provider's log, held
    # by the provider and readable after a restart. It joins the OUTLIVES row
    # for the same reason a `Lease` is there: the process dying does not move it.
    "outlives": ("File", "Path", "Dir", "Handle", "Db", "Table", "Row",
                 "Blob", "Object", "Lock", "Lease", "Pid", "Cursor"),
    "dies": ("Socket", "Conn", "Connection", "Stream", "Channel", "Fd",
             "Pipe", "Pool", "Session", "Client"),
}


def _referent_of_resource(resource: Optional[str]) -> str:
    if not resource:
        return REFERENT_UNKNOWN
    for hint in _OUTLIVES_HINTS["outlives"]:
        if hint.lower() in resource.lower():
            return REFERENT_OUTLIVES
    for hint in _OUTLIVES_HINTS["dies"]:
        if hint.lower() in resource.lower():
            return REFERENT_IN_PROCESS
    return REFERENT_UNKNOWN


def _acquire_resources(ir: Optional[dict]) -> dict:
    """extern name -> the resource type it acquires (its `returns`), for the
    `extern acquire` declarations. Read straight off the IR the frontend owns;
    never edited here."""
    out: dict = {}
    for ext in (ir or {}).get("externs") or []:
        if ext.get("class") == "acquire" and ext.get("returns"):
            out[ext["name"]] = ext["returns"]
    return out


def boundary_of(step: "Step", ir: Optional[dict] = None) -> dict:
    """Classify one recorded step's boundary state — what, if anything, of it
    outlives the process.

    This is the WAL's real payload.  A pure in-process effect (an author
    ``effect`` over a local ``Map``) classifies as ``in-process``: after a
    crash there is nothing of it left to undo.  An emission classifies as a
    ``process-crossing`` and carries whether a compensation was declared for
    it.  A provision is registry state, gone with the process.
    """
    kind = step.kind
    if kind == KIND_EMISSION:
        return {
            "class": "emission",
            "referent": REFERENT_PROCESS_CROSSING,
            "compensated": step.compensation is not None,
            "detail": step.detail or {},
        }
    if kind == KIND_COMPENSATION:
        return {"class": "compensation", "referent": REFERENT_PROCESS_CROSSING,
                "for": (step.detail or {}).get("for")}
    if kind == KIND_PROVISION:
        return {"class": "provision", "referent": REFERENT_IN_PROCESS,
                "key": (step.detail or {}).get("key")}
    if kind == KIND_EFFECT:
        # an author `effect X undo Y`. Is X an `extern acquire` whose referent
        # outlives us? The recorder does not capture the extern name for an
        # effect (its inverse is a closure), so absent an explicit descriptor
        # this is an in-process effect. When the step carries an explicit
        # acquire `resource`, decide by the stated policy.
        resource = (step.detail or {}).get("resource")
        if resource is not None:
            return {"class": "acquire", "resource": resource,
                    "referent": _referent_of_resource(resource)}
        return {"class": "in-process", "referent": REFERENT_IN_PROCESS}
    # boundary / hinge / opaque — nothing that outlives, nothing to reconstruct
    return {"class": kind, "referent": REFERENT_IN_PROCESS}


def inverse_descriptor(step: "Step", ir: Optional[dict] = None) -> dict:
    """The inverse of ``step`` as a DESCRIPTION that survives the process, or an
    honest flag that it is a closure and does not.

    Reconstructible ⟺ the inverse is a named boundary operation with captured
    concrete arguments — something a fresh process can re-issue against the
    world.  The recorder captures concrete arguments for exactly one thing: an
    **emission** (``key.method(args)`` recorded through the service proxy).
    Every other inverse the accumulator holds — a compensation lambda, a
    provision withdrawal (runtime-derived, R5), an author ``undo`` over a local
    handle — is a **closure** over process memory: the recorder has its source
    site but not a re-issuable call, so after a restart it cannot be run and
    this says so.

    A record may instead be appended with an *explicit* descriptor (see
    :meth:`WriteAheadLog.record_boundary`) when a boundary effect knows its own
    inverse call and arguments — that is the reconstructible path a durable
    resource (a file to unlink, a row to delete) takes.
    """
    explicit = getattr(step, "inverse_op", None)
    if explicit is not None:
        return {"reconstructible": True, "op": explicit,
                "why": "explicit boundary descriptor: a named call with "
                       "captured arguments, re-issuable in a fresh process"}
    if step.kind == KIND_EMISSION:
        # an emission has no inverse (one-way). Its record anchors the
        # boundary; a compensation, if any, is a *separate* step.
        return {"reconstructible": False,
                "reason": "an emission is a one-way crossing; it has no inverse"}
    if not step.revertible:
        return {"reconstructible": False,
                "reason": f"{step.kind}: nothing of the author's to undo"}
    return {
        "reconstructible": False,
        "reason": ("closure over in-process memory — the recorder holds this "
                   "inverse's source site but not a re-issuable call with "
                   "captured arguments, so a fresh process cannot run it"),
        "site": step.site,
        "source": step.source,
    }


def _wal_record(step: "Step", component: str, seq: int,
                ir: Optional[dict] = None) -> dict:
    """The durable record for one committed step.

    Item 250 Slice 2 makes the fork's three CLASSIFICATION INPUTS durable — the
    recorded capability ``scope``, whether an emission carries a ``compensated``
    offset, and the declared ``undoIdempotent`` register entry. Slice 1 keyed the
    scope-gated rewind (Decision 2) and the two hazard refusals (Decision 3/5) on
    live in-process :class:`Step` attributes, which die with the process, so a
    post-mortem reader could not reproduce the partition it is asked to trust and
    an offline branch surface had no honest input. All three are ABSENT BY
    DEFAULT — written only when the step actually declares them — so every record
    a pre-250 composition writes stays byte-identical and no WAL golden moves.
    """
    return {
        "record": "effect",
        "seq": seq,
        "component": component,
        "stepIndex": step.index,
        "kind": step.kind,
        "label": step.label,
        "site": step.site,
        "source": step.source,
        "origin": step.origin or {},
        "boundary": boundary_of(step, ir),
        "inverse": inverse_descriptor(step, ir),
        **({"scope": step.scope} if step.scope is not None else {}),
        **({"compensated": True} if step.compensation is not None else {}),
        **({"undoIdempotent": step.undo_idempotent}
           if step.undo_idempotent is not None else {}),
        # issue #1609: absent unless the step was recorded inside another
        # component's required-service crossing
        **({"within": step.within} if step.within is not None else {}),
    }


def _last_newline_offset(handle, size: int) -> int:
    """Offset of the last ``b"\\n"`` in an open binary file of ``size`` bytes, or
    ``-1`` when it holds none. Scans backward in chunks so a large WAL is not read
    whole into memory. Byte-identical in behaviour to ``revl.wal``'s copy."""
    chunk = 4096
    pos = size
    while pos > 0:
        step = min(chunk, pos)
        pos -= step
        handle.seek(pos)
        buf = handle.read(step)
        idx = buf.rfind(b"\n")
        if idx != -1:
            return pos + idx
    return -1


def _seal_torn_tail(path: str, *, allow_unsynced: bool = False) -> None:
    """Truncate a never-acknowledged partial trailing write so the WAL ends at a
    clean record boundary before it is appended to (issue #535).

    A durable WAL always ends in a newline (each record is one fsync'd
    ``json + "\\n"``). A file that does not is carrying a torn final write (a real
    ``kill -9`` can leave one). Reopening in append mode WITHOUT sealing merges
    that torn tail into the next record — one unparseable line that swallows the
    new record, then MID-FILE corruption the item 413 gate refuses forever. This
    removes exactly the non-newline-terminated tail (truncating to just after the
    last newline, or to empty when there is none) and fsyncs; a completed,
    newline-terminated record is never touched. Behaviourally identical to
    ``revl.wal.seal_torn_tail`` — the reader copies agree, and so do the sealers.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return
    if size == 0:
        return
    with open(path, "rb") as handle:
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return
        cut = _last_newline_offset(handle, size)
    new_len = cut + 1
    if new_len == size:
        return
    with open(path, "r+b") as handle:
        handle.truncate(new_len)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except (OSError, ValueError) as error:
            if not allow_unsynced:
                raise ReplayError(
                    "write-ahead log fsync failed while sealing the torn tail; "
                    "the log is not known to be durable"
                ) from error


def _next_seq(path: str) -> int:
    """The seq a reopened WAL must resume from: one past the highest seq
    already on disk, or 0 for a new or empty log.

    A session's WAL owns ONE strictly increasing seq space for its whole
    lifetime. A ``--watch`` reload reopens the same file in append mode
    (:meth:`Recorder.open_wal`), so a fresh :class:`WriteAheadLog` that reset
    ``_seq`` to 0 would collide in seq-space with the records the prior
    generation already wrote — and recover keys discharge descriptors by seq,
    so a duplicated seq lets a committed transaction's rollback be replayed or
    an aborted one's be skipped (item 325). Reopen therefore RESUMES the
    counter; it never resets over a non-empty log. A torn final record (a real
    ``kill -9`` can leave one) is skipped, exactly as :meth:`read` tolerates it.
    """
    highest = -1
    try:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue  # a partial final record — the crash itself
                seq = entry.get("seq")
                if isinstance(seq, int) and seq > highest:
                    highest = seq
    except OSError:
        return 0  # no log yet: a new session starts its seq space at 0
    return highest + 1


#: The IR keys whose string values are where a document was read from, not
#: what it says. `composition_digest` reduces them to a basename, so the same
#: composition compiled from another working directory digests the same.
_LOCATION_KEYS = frozenset({"file", "source"})


def _without_locations(node: Any) -> Any:
    if isinstance(node, dict):
        return {key: (os.path.basename(value)
                      if key in _LOCATION_KEYS and isinstance(value, str)
                      and value.endswith(".rvl") else _without_locations(value))
                for key, value in node.items()}
    if isinstance(node, (list, tuple)):
        return [_without_locations(value) for value in node]
    return node


def composition_digest(ir: dict) -> str:
    """The digest a WAL header carries for the composition that wrote it
    (issue #1477): sha256 over the IR's canonical JSON, with each `.rvl` path
    under a `file`/`source` key reduced to its basename. `revl recover
    --composition FILE` compiles FILE, digests it the same way, and refuses to
    replay the log through it unless the two agree."""
    import hashlib  # noqa: PLC0415 - stdlib, only when a log is opened with an IR
    canonical = json.dumps(_without_locations(ir), sort_keys=True,
                           separators=(",", ":"), default=str)
    return "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _wal_end_offset(handle) -> Optional[int]:
    """The byte length of the open WAL ``handle`` before a record is appended,
    or None when it has no file descriptor to measure."""
    try:
        return os.fstat(handle.fileno()).st_size
    except (OSError, ValueError, AttributeError):
        return None


def _drop_unsynced_tail(handle, start: Optional[int]) -> None:
    """Truncate a just-appended record whose fsync failed (issue #2345).

    The caller is already raising the fsync failure, so this is best effort:
    when the truncate fails too, the record stays, unsynced, and the run still
    stops on the error being raised."""
    if start is None:
        return
    try:
        os.ftruncate(handle.fileno(), start)
        handle.seek(0, os.SEEK_END)
    except (OSError, ValueError):
        return
    try:
        # make the cut itself durable, or a power loss could bring the record
        # back; on a target that refused the record's fsync this fails too,
        # and the run is stopping anyway
        os.fsync(handle.fileno())
    except (OSError, ValueError):
        pass


class WriteAheadLog:
    """A durable, append-only log of committed effects and their inverse
    descriptors (roadmap item 47).

    Append-only and flushed+``fsync``'d per record, so a record that a caller
    saw acknowledged is on disk before the effect it describes is allowed to
    matter — the write-ahead discipline.  The on-disk format is JSON Lines: a
    header line, one line per committed effect, and a terminal marker
    (``activation-complete`` on a clean activation, absent after a crash).  That
    presence-or-absence is the whole roll-forward vs roll-back decision.

    A WAL never holds a live runtime object; it holds descriptions.  That is
    the point — it has to survive the process that produced it.
    """

    def __init__(self, path: str, ir: Optional[dict] = None,
                 generation: Optional[int] = None, *,
                 allow_unsynced: bool = False) -> None:
        self.path = path
        self._allow_unsynced = allow_unsynced
        self._ir = ir
        self._generation = generation
        self._seq = 0
        self._handle = None
        # design 460 §4: the admission a turn's activation body is running under,
        # set by the session around the plug (`begin_decision`/`end_decision`) so
        # every crossing the body journals is tagged with the `decisionId` and a
        # per-decision `ordinal`. Absent (the default) means no admission is being
        # applied, and every record is written byte-identical to today's. The
        # ordinal is a stable position WITHIN one decision, independent of the
        # session-wide `_seq`, so a fresh process serves a fenced crossing by
        # `(decisionId, ordinal)` regardless of where the crossing landed in seq.
        self._admit_decision_id: Optional[str] = None
        self._admit_ordinal = 0
        # issue #2757: an optional OBSERVER of every record once it is durable.
        # The signed receipt writer (`revl.action_receipt_writer`) holds the key
        # and this module is stdlib-only, so it reaches here as a bare callable,
        # the same shape the model-decision sink takes. None (the default) is a
        # log that behaves, byte for byte, as it did before.
        self._observer: Optional[Callable] = None
        # item 256 Slice 3: the log is plaintext at rest for the life of the run
        # and is created 0644, so a `Secret[T]` argument is redacted before it
        # reaches `_write`, not after. Built from the same IR marking the
        # recorder reads.
        self.secrets = confidential.SecretIndex(ir or {})

    # -- writing -----------------------------------------------------------

    def open(self) -> "WriteAheadLog":
        directory = os.path.dirname(os.path.abspath(self.path))
        if directory:
            os.makedirs(directory, exist_ok=True)
        # A --watch reload reopens a WAL a prior generation may have left with a
        # torn final write. Seal that never-acknowledged partial line FIRST, so
        # this generation's records append onto a clean newline boundary instead
        # of merging into it and corrupting the file mid-flight (issue #535).
        _seal_torn_tail(self.path, allow_unsynced=self._allow_unsynced)
        # Resume this session's monotonic seq space from whatever is already on
        # disk. On the first open the log is new (or empty) and this is 0; on a
        # --watch reload the same file already carries the prior generation's
        # records, and resuming here — rather than the constructor's _seq = 0 —
        # is what keeps a reopened WAL from restarting seq at 0 and colliding
        # with them (item 325; see _next_seq).
        self._seq = _next_seq(self.path)
        self._handle = open(self.path, "a", encoding="utf-8")
        if self._handle.tell() == 0:
            header = {"record": "header", "walVersion": WAL_VERSION,
                      "generation": self._generation,
                      "guarantee": WAL_GUARANTEE}
            if self._allow_unsynced:
                header["durability"] = "unsynced-opt-out"
            # issue #1477: name the composition this log belongs to, so
            # `revl recover --composition FILE` can refuse to replay the log's
            # descriptors through a DIFFERENT composition's host bodies. Only
            # when the log was opened with an IR; a bare log (`ir={}`) keeps
            # the header it always had.
            if self._ir:
                header["composition"] = composition_digest(self._ir)
            self._write(header)
        elif self._ir:
            # issue #1477: a REOPENED log (a `--watch` reload, or a later run
            # reusing the file, #641/#642) may belong to a different
            # composition than the one its header names. Record this opening's
            # own digest, from the next seq on, so recover can bind each
            # generation's records to the composition that wrote them.
            self._write({"record": "generation", "generation": self._generation,
                         "fromSeq": self._seq,
                         "composition": composition_digest(self._ir)})
        if self._allow_unsynced:
            self._write({"record": "durability-opt-out", "fromSeq": self._seq})
        return self

    def __enter__(self) -> "WriteAheadLog":
        return self.open()

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def is_open(self) -> bool:
        """Whether this log can still be appended to. A closed log is not a
        durable sink, so a caller holding one must treat it as absent rather
        than write into it and take `ReplayError` at the crossing."""
        return self._handle is not None

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None

    def attach_observer(self, observer: "Optional[Callable]") -> None:
        """Hand every record this log makes durable to ``observer(record)``, or,
        with None, stop (issue #2757).

        The observer sees a record only AFTER it is durable, so it never
        accounts for a write that was cut back out (issue #2345). It must be
        total: this log does not catch what it raises, because an observer that
        can fail silently is exactly an accountability gap. The record it is
        handed is the one written, by reference, and it must not mutate it."""
        self._observer = observer

    def _write(self, record: dict) -> None:
        if self._handle is None:
            raise ReplayError("write-ahead log is not open — call open() first")
        start = _wal_end_offset(self._handle)
        self._handle.write(json.dumps(record, sort_keys=True) + "\n")
        self._handle.flush()
        try:
            os.fsync(self._handle.fileno())
        except (OSError, ValueError) as error:
            if not self._allow_unsynced:
                # issue #2345: a record that is not durable is not claimed. Cut
                # it back out of the file, so neither this process nor a later
                # reader acts on a record the run was told had failed.
                _drop_unsynced_tail(self._handle, start)
                raise ReplayError("write-ahead log fsync failed") from error
        if self._observer is not None:
            self._observer(record)

    def record_emission_outcome(self, seq: Optional[int], outcome: str,
                                 *, detail: Optional[dict] = None,
                                 ceiling: Optional[dict] = None) -> None:
        """Record completion, failure or refusal for a previously journalled
        emission.

        `ceiling` is the runtime meter's observed counts (`{token: {calls,
        bytes, elapsed}}`) for a declared-ceiling crossing (issue #2688), the
        durable half of "the audit JSON shows the observed count". Absent for
        an undeclared crossing, so its record is byte-identical."""
        if seq is None:
            return
        record = {"record": outcome, "seq": seq}
        if detail:
            record["error"] = detail
        if ceiling:
            record["ceiling"] = ceiling
        self._write(record)

    def append_step(self, step: "Step", component: str) -> dict:
        """Write one committed effect ahead of it mattering."""
        record = _wal_record(step, component, self._seq, self._ir)
        self._seq += 1
        self._write(record)
        return record

    def record_boundary(self, component: str, label: str, *, resource: str,
                        inverse_op: dict, kind: str = KIND_EFFECT,
                        undo_idempotent: bool = False,
                        register: Optional[str] = None) -> dict:
        """Append a boundary effect with an EXPLICIT, reconstructible inverse.

        For a durable resource (a file, a row) whose inverse is a known named
        call with captured arguments — the reconstructible path.  ``inverse_op``
        is ``{"receiver","method","args"}``; recovery re-issues it against the
        world in a fresh process.

        ``undo_idempotent`` is item 309's idempotency register entry for this
        family, the same declaration :meth:`record_discharge_descriptor` carries
        for the transactional family. Absent-by-default (``False``) keeps every
        pre-309 caller's record byte-identical; when the author declares the
        inverse idempotent, `recover` replays it freely on every run. Left
        undeclared, `recover` fences it (item 309 §3a): at most one unfenced
        attempt runs across abort and any number of recovery runs, and every
        run after that reports fenced-before-attempt residue instead of
        double-applying it.
        """
        referent = _referent_of_resource(resource)
        record = {
            "record": "effect", "seq": self._seq, "component": component,
            "stepIndex": None, "kind": kind, "label": label,
            "site": None, "source": None, "origin": {"phase": "activation"},
            "boundary": {"class": "acquire", "resource": resource,
                         "referent": referent},
            "inverse": {"reconstructible": True, "op": inverse_op,
                        "why": "explicit boundary descriptor: a named call with "
                               "captured arguments, re-issuable in a fresh "
                               "process",
                        **({"undo_idempotent": True} if undo_idempotent else {}),
                        **({"register": register} if register else {})},
            # design 460 §4: tag with the admission being applied, when one is
            # open, so the audit joins this crossing to its decision and forward
            # recovery reads the crossings a decision journalled. Absent otherwise.
            **self._admit_tag(),
        }
        self._seq += 1
        self._write(record)
        return record

    def record_discharge_descriptor(
            self, entry: str, *, receiver: str, method: str, args: list,
            origin: Optional[dict] = None, witness: Any = None,
            idempotency: Optional[str] = None,
            undo_idempotent: bool = False,
            register: Optional[str] = None,
            offsets: Optional[int] = None) -> dict:
        """Append the WAL discharge-descriptor for one witnessed (`transactional`)
        inverse or one `compensation` (docs/design/teardown-contract.md, "WAL
        descriptor"; owned by the witnessed-wal-recover slice on the py tier).

        This is the record the Slice-2 teardown loop writes at REGISTRATION for
        an entry whose inverse/offset a fresh process must be able to re-issue
        after a crash. It is a NAMED-CALL descriptor with captured serializable
        arguments, never a closure (243 rule 4, 247 decision 5): a closure after
        a crash is residue, not recovery.

        The named-call field is ``call: {"receiver","method","args"}`` — the same
        re-issuable shape :meth:`record_boundary` writes and
        :meth:`revl.recovery.World.key`/``apply_inverse`` already key off. Writer
        and reader agree on ``receiver`` (the ``call.key`` spelling the contract
        first drafted is reconciled to ``receiver`` here so no adapter shim is
        needed). ``seq`` is the registration order on the shared stack; recover
        replays reverse-seq within a phase and SKIPS any seq named in a durable
        discharge record (:meth:`record_discharge`).
        """
        if entry not in ("transactional", "compensation"):
            raise ReplayError(
                f"discharge descriptor entry must be 'transactional' or "
                f"'compensation', got {entry!r}")
        # item 256 Slice 3: the descriptor is durable plaintext, so a declared
        # `Secret[T]` position and any value a marking already redacted are
        # replaced before the record is built. `witness` is the same value again
        # under a second key, so it goes through the same funnel — redacting one
        # spelling and not the other would leak on the next line.
        secret = self.secrets.crossing(method=method, key=receiver,
                                       component=receiver)
        # `args=None` is a named call whose arguments could not be captured at
        # registration without evaluating a crossing early (a compensation whose
        # argument is itself a call runs that call only when it is owed). The
        # record says so with `null` rather than a list that looks complete.
        safe_args = (None if args is None
                     else confidential.redact_args(args, secret, _describe))
        safe_witness = _describe(witness)
        record = {
            "record": "discharge-descriptor",
            "seq": self._seq,
            "entry": entry,
            "call": {"receiver": receiver, "method": method, "args": safe_args},
            "origin": origin or {},
            "witness": safe_witness,     # transactional only; durable data, not a handle
            "idempotency": idempotency,  # author-supplied key where present (item 309)
            # item 309: the inverse's idempotency register, carried into the WAL
            # so a FRESH-process `recover` reads it (the descriptor, not the
            # source, is what recover has). `undo_idempotent` gates free vs
            # fenced replay in `_roll_back`; `register` is the honesty tier the
            # audit prints. Absent-by-default keeps every pre-309 descriptor
            # byte-identical: only written when the author declared it.
            **({"undo_idempotent": True} if undo_idempotent else {}),
            **({"register": register} if register else {}),
            # issue #1369: a compensation names the `seq` of the emission's
            # `effect` record it offsets. The link lives here, not on the effect
            # record, because that record is written AHEAD of the host body and
            # this one only after it returns. Recovery counts the emission as
            # offset exactly when this descriptor's seq is settled or ran.
            **({"offsets": offsets} if offsets is not None else {}),
            # design 460 §4: the admission this inverse was registered under, when
            # one is open. Absent otherwise, so a pre-460 descriptor is byte-identical.
            **self._admit_tag(),
        }
        self._seq += 1
        self._write(record)
        return record

    def record_fence(self, seq: int) -> dict:
        """Append the per-inverse `replay-fence` record for one UNDECLARED
        (non-idempotent) transactional inverse, item 309 §3a.

        Written and fsync'd BEFORE the inverse is applied, on EVERY apply path
        (the in-process abort's Phase 1 and each `revl recover` roll-back), so a
        later recovery run that finds the fence does NOT re-apply — at-most-once
        holds across abort-then-crash and any number of recovery runs. The fence
        proves an attempt was ABOUT TO START, never that it ran: a crash between
        fence and apply leaves 'fenced-before-attempt, outcome unknown'. Consume-
        before-fire, the same ordering `record_approval_consumed` uses for a
        grant. A torn fence line (a real `kill -9` mid-append) is discarded by
        the reader exactly as any torn record, so it implies the apply never ran.

        A DECLARED-idempotent inverse needs NO fence (it replays freely) — a
        payoff of declaring: the abort of a fully-declared composition writes
        zero extra records. This record is a new WAL record kind and lands inside
        item 413's integrity envelope (a forged fence could suppress a needed
        replay or force a double one — the class 413's hash chain exists for);
        413's gates are untouched here."""
        record = {"record": "replay-fence", "seq": seq}
        self._write(record)
        return record

    def record_deferred_emission(self, *, receiver: str, method: str,
                                 args: list,
                                 idempotency: Optional[str] = None,
                                 register: Optional[str] = None) -> dict:
        """Append the class-(b) deferral-queue descriptor at ENQUEUE (item 245,
        docs/design/245-session-commit.md, Decision 3). The intent is logged
        here, at the call site of the deferred emission; the OUTCOME is a later
        ``flushed`` record written after the host body fires, so the WAL never
        claims a crossing that has not happened.

        A NAMED-CALL descriptor with captured serializable arguments, never a
        closure (243 rule 4) — a crashed session's queue must be enumerable from
        the log alone. Draws from the session's single ``_seq`` counter, so a seq
        is a position in the session, not a per-kind index.

        `receiver` is the required-service KEY, not the service, so the declared
        `Secret[T]` positions are resolved through the requiring component's
        `requires` map and, failing that, by operation name — the checker's own
        keying (item 256 Slice 3, §7b).

        item 440 §(b): `idempotency` carries the key VALUE captured at enqueue —
        the thing a fresh-process re-issue must repeat for the remote to dedup —
        and `register` the extern's declaration register (`keyed`/`declared`).
        Both are what `revl.recovery`'s re-issue seam reads to decide whether an
        OWED emission may be auto-fired after a crash; absent (the pre-440
        default) means it never can be, which is the fail-closed direction. Both
        are absent-by-default, so a pre-440 descriptor is byte-identical."""
        secret = self.secrets.crossing(method=method, key=receiver)
        record = {
            "record": "deferred-emission",
            "seq": self._seq,
            "call": {"receiver": receiver, "method": method,
                     "args": confidential.redact_args(args, secret, _describe)},
            "origin": {"key": receiver, "method": method},
            "idempotency": idempotency,
            **({"register": register} if register else {}),
            # design 460 §4: the admission this deferral was enqueued under, when
            # one is open. Absent otherwise, so a pre-460 descriptor is byte-identical.
            **self._admit_tag(),
        }
        self._seq += 1
        self._write(record)
        return record

    def record_approval_granted(self, entry: dict) -> dict:
        """Append the ``approval-granted`` record for a human yes to a class-(c)
        crossing (item 246, docs/design/246-auto-approve.md, Decision 3). Names
        the ticket hash, the reach-closure candidate hash, the component, and the
        fields the human saw, so the audit can answer "which human decision
        authorized this crossing". Consumes no seq — like ``commit-approved`` it
        names facts, it is not an effect.

        Item 251 Slice 2 (additive, no seq change) extends the recorded ``entry``
        with the distiller's shape-key fields when the grant site supplies them:
        the crossing's ``realm``, its ``taintOrigins`` (the post-endorsement
        runtime taint at the sink), its bound ``resourceScopes`` and resource-bound
        ``classCCapabilities`` (the registered-resource projection - the
        ``host=``/``path=``/``table=`` values that actually crossed, NOT the whole
        ``argsDigest`` hash), and the attributed ``operator``. All are optional
        keys spliced from ``entry``, so a grant site that supplies none records
        byte-identically to before."""
        record = {"record": "approval-granted", **entry}
        self._write(record)
        return record

    def record_distillation_applied(self, entry: dict) -> dict:
        """Append the ``distillation-applied`` record when an operator applies a
        distilled `AutoApproveRule` into the live policy (roadmap item 251, Slice
        2). Names the ``rule`` text, the operator who applied it (``reviewedBy``),
        the operator whose repeated yeses it encodes (``distilledBy``), the ledger
        window / grant ids it was distilled from (``distilledFrom``), the
        blast-radius snapshot, and ``appliedAt`` - so the item-27 causal trace can
        answer "what auto-approved this crossing and on whose authority" through
        the rule to the operator and to the original yeses (design §4). Consumes no
        seq: like ``approval-granted`` it names a consent fact, not an effect."""
        record = {"record": "distillation-applied", **entry}
        self._write(record)
        return record

    def record_distillation_revoked(self, entry: dict) -> dict:
        """Append the ``distillation-revoked`` record when an operator retires a
        distilled `AutoApproveRule` from the live policy (roadmap item 251, Slice
        2), the symmetric partner of ``distillation-applied``. Names the ``rule``
        text and the operator who revoked it (``revokedBy``), so the next matching
        crossing prompts again (fail-closed) and the audit tells an operator's cut
        from a natural lapse. Consumes no seq."""
        record = {"record": "distillation-revoked", **entry}
        self._write(record)
        return record

    def record_quorum_event(self, kind: str, entry: dict) -> dict:
        """Append one record of the MULTI-PARTY decision graph (roadmap item 471).

        A `require N of {a, b, c}` rule turns a class-(c) crossing into a
        question several humans answer, so the audit has to say WHO voted, on
        WHICH question, and HOW the decision closed - not just that some yes
        eventually authorized a fire. The eight kinds are one family with one
        shape (`{"record": <kind>, **entry}`), which is why they share a writer
        and why `kind` is validated against a closed set (a typo must not write a
        record no reader knows):

        * ``quorum-open`` - the question entered voting: the required count, the
          named approver set, the proposer, the ticket hash and candidate hash it
          is bound to, and the deadline the votes are bound to.
        * ``quorum-vote`` - one COUNTED vote, by one operator, with its vote id.
        * ``quorum-refused`` - a vote (or an escalate/override attempt) that was
          NOT counted, with the reason: duplicate voter, closed decision, expired,
          not in the approver set, a stale candidate, or a self-approval.
        * ``quorum-satisfied`` - the decision that admits, carrying ``counted``,
          ``require`` and ``satisfiedBy`` (``votes`` or ``override``), so an
          emergency override is legible as an override and can never be mistaken
          for a quorum of votes.
        * ``quorum-denied`` - the decision that refuses, when enough approvers
          voted no that no further vote could reach the count.
        * ``quorum-expired`` - the timeout: the deadline passed with the question
          undecided, so no later vote can be counted against it.
        * ``quorum-escalated`` - an operator handed the question up (the vote
          path closes; only the override path can still admit it).
        * ``quorum-revoked`` - the request or a vote was withdrawn.

        Consumes no seq: like ``approval-granted`` these name consent facts (who
        was asked, who answered, what was decided), not effects. The effect is
        still the one ``approval-consumed`` + emission pair the decision
        authorizes, so a decision on disk always has its authority behind it."""
        if kind not in _QUORUM_RECORDS:
            raise ValueError(
                f"unknown quorum record kind {kind!r} - expected one of "
                f"{', '.join(sorted(_QUORUM_RECORDS))}")
        record = {"record": kind, **entry}
        self._write(record)
        return record

    def record_approval_consumed(self, request_id: str, *,
                                 use: int | None = None,
                                 scope: str | None = None) -> dict:
        """Append one SPEND, durably, BEFORE the authorized crossing runs (item
        246, Decision 3: consume-before-fire). A crash between this record and
        the fire leaves consumed-but-unfired, which is fail-closed: a fresh
        approval is needed, and the world saw at most one fire on this spend.

        ``use`` (issue #1781) is the 1-based index of this spend for
        ``requestId`` in the session. The session's per-call path (ticket
        approvals, item-344 standing grants, item-251 distilled rules) and the
        activation gate's two-phase spend always pass it, so one multi-use
        grant's spends are told apart by ``(requestId, use)``. The runtime path
        for an approval threaded into an emission spends a single-use entry and
        writes no ``use``.

        What follows on the record:

        * after the session's per-call path, an ``approval-emission`` with the
          same ``requestId`` and ``use`` once the crossing RETURNED. A spend
          with no such emission was either never fired or raised mid-crossing,
          and a reader must treat it as owed or ambiguous, never as fired;
        * after the runtime path, an ``approval-emission`` with the same
          ``requestId`` (no ``use``) once the threaded crossing fired;
        * after an activation-gate spend, no ``approval-emission``: that
          crossing is part of the activation body, which ``activation-complete``
          records.

        ``revl recover`` does not read these records (src/revl/wal.py); they are
        the audit trail."""
        record = {"record": "approval-consumed", "requestId": request_id,
                  "seq": self._seq}
        self._seq += 1
        if use is not None:
            record["use"] = use
        if scope is not None:
            record["scope"] = scope
        self._write(record)
        return record

    def record_admit_decided(self, *, decision_id: str, turn: dict,
                             expected: dict, spends: list, components: list,
                             keys: list) -> dict:
        """Append the `admit-decided` stage record (design 460 §2, §2.1): the
        durable `CommitDecisionRecord` a fresh process re-derives an admission
        from. Written AFTER every pre-plug gate cleared and the spends were
        committed and BEFORE the plug, so a decision on disk always has its
        authority (`approval-consumed`) behind it (§2, the fail-closed order).

        `turn` is the per-turn source verbatim in a re-admittable bundle
        (`{"sources", "granted", "modules"}`), never the compiled IR: a restart
        re-runs the checker and the untrusted-author profile, so a turn the
        current checker now refuses fails loudly instead of resuming on stale
        authority (§2.1). `expected` is the two-halved surface CAS target
        (`{generation, surfaceEpoch, baseManifestHash, classMapDigest}`).
        `spends` names the `approval-consumed` records this decision committed, so
        the audit join gains a `decided` hop. Consumes a seq: it is an ordered
        event on the session's single seq space, ahead of every crossing the
        turn's activation body journals."""
        record = {
            "record": "admit-decided", "seq": self._seq,
            "decisionId": decision_id, "turn": turn, "expected": expected,
            "spends": list(spends), "components": list(components),
            "keys": list(keys),
        }
        self._seq += 1
        self._write(record)
        return record

    def record_admit_applied(self, *, decision_id: str, generation: int,
                             surface_epoch: int) -> dict:
        """Append the `admit-applied` stage record (design 460 §2): the plug
        settled and the turn was adopted into the live composition. Carries the
        `decisionId` and the `{generation, surfaceEpoch}` observed when it was
        written, so forward recovery can tell an advanced decision from an owed
        one. Consumes a seq — it lands strictly after every crossing the
        activation body journalled and before `admit-finalized`."""
        record = {
            "record": "admit-applied", "seq": self._seq,
            "decisionId": decision_id,
            "observed": {"generation": generation, "surfaceEpoch": surface_epoch},
        }
        self._seq += 1
        self._write(record)
        return record

    def record_admit_finalized(self, *, decision_id: str, generation: int,
                               surface_epoch: int) -> dict:
        """Append the `admit-finalized` stage record (design 460 §2): the
        per-generation indexes were installed, so the surface the class map
        describes matches what is live. Its presence is the terminal proof a
        decision fully committed; forward recovery skips a decision that carries
        it. Consumes a seq — the last of the three on this admission."""
        record = {
            "record": "admit-finalized", "seq": self._seq,
            "decisionId": decision_id,
            "observed": {"generation": generation, "surfaceEpoch": surface_epoch},
        }
        self._seq += 1
        self._write(record)
        return record

    def record_admit_abandoned(self, *, decision_id: str, reason: str) -> dict:
        """Append the `admit-abandoned` terminal record (design 460 §2): a
        decision that will never reach `applied` — a plug that raised
        (`plug-failed`), a latch at the plug seam (`estop`), or a surface that
        drifted under it (`stale`). It is a terminal record, not a stage: forward
        recovery treats a decision it closes as settled and finalizes nothing over
        it. Consumes a seq so it orders after the `decided` it closes."""
        record = {
            "record": "admit-abandoned", "seq": self._seq,
            "decisionId": decision_id, "reason": reason,
        }
        self._seq += 1
        self._write(record)
        return record

    # -- design 460 §4: the decision context and the fenced-crossing journal --

    def begin_decision(self, decision_id: str) -> None:
        """Open the admission window `decision_id` runs its activation body in
        (design 460 §4). While it is open every crossing the body journals is
        tagged with `decisionId` and an incrementing per-decision `ordinal`, so a
        fresh process can find each crossing's record by `(decisionId, ordinal)`
        and serve a completed fenced one from the journal instead of dispatching
        it again. The session opens this around the plug in `_wire_turn` and
        closes it (`end_decision`) whether the plug settles or raises. Nested or
        re-opened windows are not a thing here — one plug, one decision — so a
        second `begin_decision` resets the ordinal, which is what a re-apply of
        the same decision wants."""
        self._admit_decision_id = decision_id
        self._admit_ordinal = 0

    def end_decision(self) -> None:
        """Close the current admission window (design 460 §4). Idempotent: a
        double close, or a close with none open, is a no-op, so the session's
        `finally` can call it unconditionally."""
        self._admit_decision_id = None
        self._admit_ordinal = 0

    @property
    def active_decision(self) -> Optional[str]:
        """The `decisionId` whose activation body is being journalled now, or
        None. Read by the crossing writers to tag their records (design 460 §4)."""
        return self._admit_decision_id

    def _admit_tag(self) -> dict:
        """The `{decisionId}` a crossing record carries when it is written under
        an open admission window, or `{}` when none is open (design 460 §4, "every
        record a turn's activation body writes carries the `decisionId`").

        Absent-by-default is load-bearing: a composition that never admits, and
        every crossing outside the plug window, writes a byte-identical record to
        today's (design 460 §7, the per-slice byte-identity exit). No `ordinal`
        here — the ordinal is a FENCED-crossing coordinate only (its own counter),
        so a decision's generic effect/emission records never perturb the position
        a fresh process serves a fenced crossing by."""
        if self._admit_decision_id is None:
            return {}
        return {"decisionId": self._admit_decision_id}

    def record_fenced_crossing_begin(self, *, receiver: str, method: str) -> int:
        """Journal that a FENCED crossing under the open admission is ABOUT TO
        dispatch, and return its `ordinal` (design 460 §4).

        A fenced crossing is exactly the one whose second attempt "cannot be
        proven safe" (item 309): no `read`/`keyed`/declared-idempotent register,
        so a fresh process must not re-dispatch it. Written and fsync'd BEFORE the
        dispatch — the same consume-before-fire fence `record_fence` uses — so a
        `kill -9` between this record and the completion leaves a `begin` with no
        `complete`, which forward recovery reads as "in flight at the cut" and
        refuses to finalize over (the §4 in-flight row), never re-dispatching it.
        A crash before this record leaves NO record, and the crossing simply runs
        for the first time on re-apply. Requires an open decision window."""
        if self._admit_decision_id is None:
            raise ReplayError(
                "record_fenced_crossing_begin outside a decision window — "
                "call begin_decision first (design 460 §4)")
        ordinal = self._admit_ordinal
        self._admit_ordinal += 1
        record = {
            "record": "admit-crossing", "seq": self._seq, "phase": "begin",
            "tier": "fenced", "call": {"receiver": receiver, "method": method},
            "decisionId": self._admit_decision_id, "ordinal": ordinal,
        }
        self._seq += 1
        self._write(record)
        return ordinal

    def record_fenced_crossing_complete(self, *, ordinal: int,
                                        outcome: Any) -> dict:
        """Journal a FENCED crossing's OUTCOME on completion (design 460 §4).

        Its presence is the only evidence a fresh process has that the first
        attempt RAN TO COMPLETION, so a re-apply serves `outcome` from here and
        dispatches zero times ("no double-run of a fenced extern", §8). `outcome`
        is what the body returned, redacted through the same funnel as any
        durable value — a fenced crossing whose recorded args were `Secret[T]`
        can still record its outcome, since the outcome is the body's return, not
        the redacted argument (§9 open question 3). Paired to its `begin` by
        `(decisionId, ordinal)`; requires an open decision window."""
        if self._admit_decision_id is None:
            raise ReplayError(
                "record_fenced_crossing_complete outside a decision window — "
                "call begin_decision first (design 460 §4)")
        record = {
            "record": "admit-crossing", "seq": self._seq, "phase": "complete",
            "tier": "fenced", "outcome": _describe(outcome),
            "decisionId": self._admit_decision_id, "ordinal": ordinal,
        }
        self._seq += 1
        self._write(record)
        return record

    def record_approval_revoked(self, request_id: str) -> dict:
        """Append the ``approval-revoked`` record when an operator retires a
        session-scoped standing grant EARLY (roadmap item 379), before its TTL or
        uses lapse. Names the grant's ``requestId`` so the audit reads the grant's
        whole life — granted, the crossings it auto-approved (each an
        ``approval-consumed`` on the same id), and this revoke — and can tell a
        grant that lapsed on its own from one an operator cut short. Consumes no
        seq: like ``approval-granted`` it names a consent fact, it is not an
        effect."""
        record = {"record": "approval-revoked", "requestId": request_id}
        self._write(record)
        return record

    def record_ticket_revoked(self, entry: dict) -> dict:
        """Append the ``ticket-revoked`` record when the operator E-Stop revokes
        a PENDING single-party question (issue #2991).

        One row per ticket, written before the session is dead, so a post-mortem
        reader (`revl recover`, `revl.wal.revoked_tickets`) can say a question
        was revoked by the halt rather than merely never answered. It is
        deliberately a different record from ``quorum-revoked`` (which closes a
        MULTI-party question) and from ``approval-revoked`` (which withdraws a
        MINTED grant): the three name three different things, and folding them
        would lose which one happened. Consumes no seq: like ``approval-granted``
        it names a consent fact, not an effect. The entry carries the ticket's
        binding (``hash``, ``candidateHash``, ``component``, ``kind``, ``round``),
        who halted it, why, and the proposers whose asking it refused."""
        record = {"record": "ticket-revoked", **entry}
        self._write(record)
        return record

    def record_approval_emission(self, request_id: str, capability: str,
                                 component: str, *,
                                 use: int | None = None) -> dict:
        """Append the ``approval-emission`` record AFTER an approved crossing
        fired (item 246, Decision 3), naming the same ``requestId`` (and, from
        the session's per-call path, the same ``use``, issue #1781) as the
        ``approval-consumed`` spend that authorized it. Written by the runtime
        path for an approval threaded into an emission, and by ``Session.call``
        once a crossing a ticket approval, standing grant or distilled rule
        covered has returned.

        The join is on ``(requestId, use)``, or on ``requestId`` alone for the
        runtime path's single-use spends. A spend with no matching emission is
        an owed or ambiguous crossing, never a silent gap. Consumes no seq: it
        names a fact about a fire that already happened."""
        record = {"record": "approval-emission", "requestId": request_id,
                  "capability": capability, "component": component}
        if use is not None:
            record["use"] = use
        self._write(record)
        return record

    def record_cache_hit(self, *, key: str, method: str,
                         grant_ids: list) -> dict:
        """Append the ``cache-hit`` record when an item-310 seam cache serves a
        LIVE entry instead of crossing (design 310 laundering point 5 / design
        462 finding 1: every hit is on the record). Names the seam
        (``key``/``method``) the hit re-delivers and the recorded grant ids the
        entry's liveness is bound to, so an audit reads a hit against the same
        authority a miss would have consumed. A FACT record, like
        ``approval-emission``: it names a delivery that already happened and
        consumes no seq. Before this writer existed `Session._record_cache_hit`
        resolved the method with ``getattr(..., None)`` and silently wrote
        nothing — the counter moved in ``state()`` but the durable audit line
        the seam slice claimed did not exist."""
        record = {"record": "cache-hit", "key": key, "method": method,
                  "grantIds": list(grant_ids)}
        self._write(record)
        return record

    def record_commit_approved(self, manifest_hash: str) -> dict:
        """Append the ``commit-approved`` marker (item 245, Decision 4). Its
        presence IS the commit verdict, written BEFORE the first flush fire and
        before the ``discharge`` record, so a crash anywhere in the
        approved-to-discharged window reads as a COMMITTED session on recover
        (the window rule, Decision 3). Binds the approved manifest hash: what the
        human approved is exactly what fires. Consumes no seq — like
        ``discharge`` it names facts about existing seqs, it is not one."""
        record = {"record": "commit-approved", "hash": manifest_hash}
        self._write(record)
        return record

    def record_flushed(self, seq: int) -> dict:
        """Append ``{"flushed": seq}`` after one deferred emission's host body
        has fired (item 245, Decision 3). Write-ahead honesty: the intent was
        logged at enqueue; the outcome is logged only after the fire, so a crash
        between the fire and this record leaves that one emission ``outcome:
        unknown`` for recover, which is the truth. Names the descriptor's own
        ``seq``; consumes no new one."""
        record = {"record": "flushed", "seq": seq}
        self._write(record)
        return record

    def record_flush_residue(self, seq: int, error: dict) -> dict:
        """Append ``flush-residue`` for a deferred emission whose host body
        RAISED at flush (item 245, Decision 3). Continue-and-record, the
        Phase-1 rule of the teardown contract: the remaining queue still flushes
        and the commit still completes, with this residue enumerated."""
        record = {"record": "flush-residue", "seq": seq, "error": error}
        self._write(record)
        return record

    def record_aborted(self, replayed: list) -> dict:
        """Append ``{"record":"aborted","replayed":[seq...]}`` after an
        in-process abort finishes its replay (item 245, Decision 3). For
        recover's benefit, not the verdict's: the ABSENCE of ``commit-approved``
        is the abort verdict. It lets recover tell a COMPLETED abort (redo
        nothing) from a CRASHED one (finish the replay); a crash before it costs
        only a redundant idempotent re-run, never a wrong one (243 rule 5)."""
        record = {"record": "aborted", "replayed": list(replayed)}
        self._write(record)
        return record

    def record_discharge(self, discharged: list) -> dict:
        """Append the WAL discharge record ``{"discharged": [seq...]}`` — the
        commit-path proof that these seqs' transactional inverses were COMMITTED
        (their mutation is the deliverable) or their compensations were discharged
        (never owed on a clean unload).

        Load-bearing (teardown-contract.md, "Commit path"): it must be DURABLE
        before the activation reports success, so that a post-commit crash before
        the terminal ``activation-complete`` marker still lets ``revl recover``
        skip the committed inverse instead of replaying a committed transaction's
        rollback. Writing goes through the same fsync'd append discipline as every
        other record."""
        record = {"record": "discharge", "discharged": list(discharged)}
        self._write(record)
        return record

    def record_fork_begin(self, *, parent: str, at: int,
                          crossed: list, would_cross: list) -> dict:
        """Append ``fork-begin`` to the PARENT WAL BEFORE the rewind touches the
        workspace (item 250, Decision 5). It makes the irreversible residue (the
        crossed set) and the enumerated unfired inverses (the would-cross set)
        durable, so a crash mid-fork does not silently lose them, and it opens the
        recoverable window: a WAL with ``fork-begin`` but no ``fork-complete`` is a
        crashed mid-fork the parent rolls back over. Consumes no seq — it names a
        lineage fact, it is not an effect."""
        record = {"record": "fork-begin", "parent": parent, "at": at,
                  "crossed": list(crossed), "wouldCross": list(would_cross)}
        self._write(record)
        return record

    def record_fork_complete(self, *, branch: str) -> dict:
        """Append ``fork-complete`` to the parent WAL AFTER the branch snapshot is
        restored (item 250, Decision 5), naming the minted branch session. Its
        presence closes the mid-fork window: the rewind finished and the branch is
        the live continuation."""
        record = {"record": "fork-complete", "branch": branch}
        self._write(record)
        return record

    def record_fork_frozen(self, *, parent: str, at: int) -> dict:
        """Append ``fork-frozen`` to the parent WAL (item 250, Decision 4/5): the
        parent is RETIRED at step ``at``, a terminal non-live state. ``recover``
        reads this and treats the parent as retired at k, never re-admitting it as
        a live continuation (the freeze `fork_confirm` performed, made durable)."""
        record = {"record": "fork-frozen", "parent": parent, "at": at}
        self._write(record)
        return record

    def record_fork_branch(self, *, branch: str, parent: str, at: int,
                           parent_wal: Optional[str] = None,
                           preserved: Optional[dict] = None,
                           not_preserved: Optional[list] = None,
                           crossed: Optional[list] = None,
                           would_cross: Optional[list] = None) -> dict:
        """Append ``fork-branch`` to the BRANCH WAL as its FIRST record (item 250,
        Slice 2). It is the branch side of the lineage Slice 1 recorded only on
        the parent: Slice 1 wrote ``fork-complete {branch}`` into the parent WAL,
        so a branch WAL read on its own could not say it was a branch, name its
        parent, or name the step it diverged at — the lineage was one-directional
        and unreadable from the artifact a post-mortem tool is handed first.

        It carries the provenance the branch actually inherits (``preserved``)
        and, explicitly, the provenance it does NOT (``not_preserved``) — the
        honest partition applied to lineage, so nothing is claimed to carry over
        that does not. It also re-states the inherited residue: the emissions that
        crossed above k and the inverses whose scope crossed and were therefore
        never fired. Both are already durable in the parent's ``fork-begin``; a
        branch explored without its parent's WAL to hand must still be able to say
        what it is standing on. It names the branch's OWN session id too, so a
        branch WAL identifies itself without the reader inferring an identity from
        a filename. Consumes no seq — it names a lineage fact, not an effect."""
        record = {"record": "fork-branch", "branch": branch, "parent": parent,
                  "at": at, "parentWal": parent_wal,
                  "preserved": dict(preserved or {}),
                  "notPreserved": list(not_preserved or []),
                  "crossed": list(crossed or []),
                  "wouldCross": list(would_cross or [])}
        self._write(record)
        return record

    def record_model_decision(self, *, component: str, step_index: int,
                              llm: dict, outcome: str,
                              evidence: Optional[dict] = None,
                              evidence_refused: Optional[dict] = None) -> dict:
        """Append ``model-decision``, the durable record of ONE model completion
        (item 250 Slice 3a, docs/design/250-session-branching.md).

        Item 121 put the model-hop vocabulary on the TRACE, read off the
        `validate_retry` seam at step-back time; it never reached the WAL, so a
        branch's model decisions died with the process and `revl compare` could
        list `decisionCause` only as not comparable. This record is the same
        `llm` payload the trace hop carries (`runtime.revl_model_hop`: the
        revl-measured latency bracket, the revl-controlled attempt count against
        the static ceiling, the host-reported model/tokens/cost, each tagged with
        its provenance), written at the crossing, keyed on the completion's own
        `effect` record by ``{component, stepIndex}``.

        Written ONLY for a crossing that carried a completion: every other
        record on the WAL is byte-identical and no WAL golden moves (the
        absent-by-default discipline of Slice 2's `scope` / `compensated` /
        `undoIdempotent`). Under a validation retry it names the LAST attempt's
        crossing (the one whose return was measured), with `attempts` counting
        every crossing that retry made; ``outcome`` is ``validated`` or
        ``exhausted`` (item 257), because the crossing cost tokens either way.

        Deliberately NOT here, stated so nobody infers them from silence: the
        prompt and response TEXT (never written anywhere), `promptDigest` (its
        taint gate lives in the driver, item 444, and a digest without the gate
        is the item 121 §4 CRITICAL), `producedSeq` (a trace seq), and the
        request-side parameters revl cannot see through the host body
        (temperature, seed, tool calls). Consumes no seq: it names a fact about
        an existing step, it is not an effect.

        Item 517 Slice 2 does not change any of that. The prompt and response
        TEXT are still never written and `promptDigest` is still absent; what
        the optional `evidence` member adds is the PROVIDER's own sealed
        account of the crossing, in which the prompt appears as a
        `prompt_binding` mode that is suppressed whenever the input's declared
        origins say it must be - the evidence-layer restatement of the same
        item 121 section 4 gate, not a way around it. `evidence_refused`
        carries the link and reason when sealing was engaged and refused, so
        the artifact states the gap instead of looking like a run that never
        engaged."""
        record = {"record": RECORD_MODEL_DECISION, "component": component,
                  "stepIndex": step_index, "outcome": outcome,
                  "llm": dict(llm)}
        # Item 517 Slice 2, absent by default on BOTH counts. A run that never
        # engaged an evidence sealer writes the Slice-3a record byte for byte,
        # so no WAL golden moves and "not sealed" stays distinguishable from
        # "sealed and the seal refused" - which is the whole reason the refusal
        # is a member of the record rather than only an exception.
        if evidence is not None:
            record["evidence"] = dict(evidence)
        if evidence_refused is not None:
            record["evidenceRefused"] = dict(evidence_refused)
        self._write(record)
        return record

    def record_determinism(self, *, seed, clock) -> dict:
        """Append ``determinism``, the fact a value re-run rests on (issue
        #2713): the RNG seed and the clock readings the recording ran under.

        Neither is on a WAL today, so a diff over recorded VALUES has no sound
        basis: `revl simulate swap` reads this record and refuses a history
        without one, naming `seedsAndClock` rather than guessing. Absent by
        default, so every caller that does not record determinism writes a
        byte-identical WAL and no golden moves. ``clock`` is the caller's own
        JSON-shaped reading (a start/end pair or a named table), kept opaque
        here because the reading is the embedding host's and this writer does
        not invent its schema. Consumes no seq: it names a fact about the run,
        it is not an effect."""
        record = {"record": RECORD_DETERMINISM, "seed": seed, "clock": clock}
        self._write(record)
        return record

    def append_timeline(self, timeline: "Timeline") -> list:
        """Write every committed step of one component's accumulator, in order."""
        return [self.append_step(step, timeline.component)
                for step in timeline.steps]

    def commit_activation(self, components: Optional[list] = None) -> dict:
        """Mark activation complete.  Its presence is roll-forward; its absence
        (the crash case) is roll-back."""
        record = {"record": "activation-complete", "generation": self._generation,
                  "components": components or []}
        self._write(record)
        return record

    def record_process_up(self, process: str, run: Optional[int],
                          components: Optional[list] = None) -> dict:
        """Append ``process-up``: this placement process came up (issue #3234).

        Written once the process serves and just before it prints its `UP`
        line, so its presence says the process crossed from activation into
        being up. `revl recover` reads a placement index's `committed` line
        (written once every process printed `UP`) as the run's commit
        decision only for a process whose WAL carries this record for the
        index's run: a `committed` line over a WAL with none is not trusted.
        Consumes no seq: it names a fact, not an effect. Additive, so the WAL
        format version is unchanged and a reader that does not know the record
        ignores it."""
        record = {"record": "process-up", "generation": self._generation,
                  "process": process, "run": run,
                  "components": list(components or [])}
        self._write(record)
        return record

    def commit_run(self) -> dict:
        """Mark the run's ORDERLY shutdown (issue #536).

        Distinct from ``activation-complete``: that marker is stamped when
        activation finishes, but the run keeps serving and the WAL keeps
        appending steady-state crossings after it. ``run-complete`` is stamped at
        teardown, so its ABSENCE distinguishes a steady-state ``kill -9`` — whose
        post-activation crossings are orphaned and must be recovered honestly —
        from a clean exit, whose recorded crossings were the program's intended,
        fully-accounted work. A crash never reaches teardown, so it never writes
        this."""
        record = {"record": "run-complete", "generation": self._generation}
        self._write(record)
        return record

    # -- reading -----------------------------------------------------------

    @staticmethod
    def read(path: str) -> dict:
        """Load a WAL from disk into ``{header, records, complete, torn}``.

        ``complete`` is whether the LATEST opening's ``activation-complete``
        marker is present: a later run reusing the file writes a ``generation``
        record and owns its own marker, so a prior opening's marker must not read
        as this one's (issue #3147).  A trailing half-written line (a genuine
        ``kill -9`` can leave one) is tolerated and reported as ``torn`` rather
        than crashing the recovery that exists to handle exactly that.

        Two integrity gates run first (item 413), fail-closed via
        :class:`WALIntegrityError`: a header ``walVersion`` outside
        :data:`SUPPORTED_WAL_VERSIONS` is refused, and an unparseable line is
        tolerated only when it is the last line in the file (mid-file corruption
        is refused rather than silently dropping a committed record). Kept
        behaviourally identical to :func:`revl.wal.read_wal`, which the
        agreement test pins.
        """
        header: dict = {}
        records: list = []
        complete = False
        torn = False
        # Read as BYTES and decode per line so a trailing record torn mid
        # multibyte-character (a genuine `kill -9`) classifies as `torn` rather
        # than raising a UnicodeDecodeError the recovery exists to absorb — kept
        # behaviourally identical to `revl.wal.read_wal`.
        with open(path, "rb") as handle:
            byte_lines = [bl.strip() for bl in handle]
        last_content = max((i for i, bl in enumerate(byte_lines) if bl),
                           default=-1)
        for index, byte_line in enumerate(byte_lines):
            if not byte_line:
                continue
            try:
                entry = json.loads(byte_line.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError):
                if index == last_content:
                    torn = True   # a partial FINAL record: the crash itself
                    continue
                raise WALIntegrityError(
                    f"WAL {path} is corrupt at line {index + 1}: an unparseable "
                    f"record with {last_content - index} line(s) after it. This "
                    "is mid-file corruption, not a crash-torn trailing line."
                ) from None
            kind = entry.get("record")
            if kind == "header":
                if header:
                    # issue #3147: a REPEATED header is a later opening's
                    # boundary (a compiled tier appending to REVL_WAL); kept
                    # in the record list, in step with revl.wal.read_wal.
                    complete = False
                    records.append(entry)
                header = entry
                version = header.get("walVersion")
                if version not in SUPPORTED_WAL_VERSIONS:
                    raise WALIntegrityError(
                        f"WAL {path} declares walVersion {version!r}, which this "
                        "reader does not support (supported: "
                        f"{sorted(SUPPORTED_WAL_VERSIONS)})."
                    )
            elif kind == "activation-complete":
                complete = True
                records.append(entry)
            elif kind == "generation":
                # issue #3147: a later opening writes this record and then owns
                # its own terminal marker. Reset, so a reused file's
                # `activation-complete` (an EARLIER opening's) is not read as the
                # latest opening's; a crash mid-activation must not borrow the
                # prior run's completion.
                complete = False
                records.append(entry)
            else:
                records.append(entry)
        return {"header": header, "records": records,
                "complete": complete, "torn": torn}

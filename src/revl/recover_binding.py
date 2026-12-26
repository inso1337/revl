"""The real world for `revl recover`: the composition's own binding (issue #1477).

Without this, recover replays a WAL against `DictWorld`, an in-memory model,
and says so (`world: "model"`). With `revl recover --composition FILE`, it
replays the WAL's discharge descriptors through the composition's own host
bodies and providers instead:

* FILE is compiled and digested exactly as the WAL header's `composition`
  digest was (`replay.composition_digest`). A log with no digest, or with a
  different one, is refused by name: replaying a log through another
  composition's host bodies would call the wrong code with the right arguments.
* The composition's emitted module is loaded through the driver's own plug seam
  (`_Driver._emit_module`, which installs extern config and bound secrets) and
  is NOT activated, so no activation body runs again.
* A descriptor whose `call.receiver` is a required-service key needs the live
  provider. Recover boots only the components that PROVIDE those keys, and what
  they in turn require, as a composition of their own. The verdict names every
  component it booted: booting a provider runs that provider's activation.
  So a provider whose activation crosses the boundary is NOT booted: it would
  make those crossings a second time. Calls through its key are declined,
  naming the provider and its crossings (`reactivation_refusals`).
* The replay itself is `runtime.replay_descriptors`, the frame's own abort path,
  so the fences, the Phase-2 budget, the `aborted` record that settles what ran,
  and the E-Stop check are the runtime's. This module adds no executor.

The world this builds declares ``kind = "real"``. It re-issues discharge
descriptors and nothing else: a legacy boundary inverse, an owed deferred
emission and a shared reclaim are not calls the runtime's replay path knows how
to make, so recover reports them as residue, not attempted, rather than model
them or guess.
"""

from __future__ import annotations

import sys
from typing import Any, Optional

from .recovery import WORLD_REAL, RecoveryError, World


class CompositionMismatch(RecoveryError):
    """The composition named on the command line is not the one the WAL was
    written by, or the WAL does not say which one it was."""


def _replay_module():
    from .mcp.session import replay_module  # noqa: PLC0415 - backend on the path
    return replay_module()


def _open_records(records: list) -> dict:
    """``{seq: (kind, call)}`` for every call the binding could still be asked
    to make: a discharge descriptor, a deferred emission, or a legacy boundary
    effect with a reconstructible inverse op (``kind`` is the record kind). A
    seq named in a `discharge` or `aborted` record is settled and needs
    nothing."""
    from .wal import settled_descriptor_seqs  # noqa: PLC0415
    settled = settled_descriptor_seqs(records)
    from .wal import seqs_of  # noqa: PLC0415
    settled |= seqs_of(records, ("flushed", "flush-residue"))
    calls: dict = {}
    for r in records:
        seq = r.get("seq")
        if seq in settled:
            continue
        if r.get("record") in ("discharge-descriptor", "deferred-emission"):
            calls[seq] = (r["record"], r.get("call") or {})
        elif r.get("record") == "effect" \
                and (r.get("inverse") or {}).get("reconstructible"):
            calls[seq] = ("effect", (r.get("inverse") or {}).get("op") or {})
    return calls


def _open_calls(records: list) -> dict:
    """``{seq: call}`` for the calls `_open_records` lists."""
    return {seq: call for seq, (_kind, call) in _open_records(records).items()}


#: The inverses the runtime registers itself, which no IR node spells: a
#: durable-cursor subscription closes through `Stream.close(cursor)`
#: (runtime `_DurableClose.descriptor`), replayed as a transactional entry.
_RUNTIME_INVERSES = {("Stream", "close"): frozenset({"transactional"})}

#: The IR keys that hold a registered inverse, and the descriptor `entry` the
#: runtime registers each as: an `undo` is a witnessed (transactional) inverse,
#: a `compensate` a compensation (`Frame.transactional` / `Frame.compensation`).
_ENTRY_OF_KEY = {"undo": "transactional", "compensate": "compensation"}


def declared_inverses(ir: dict) -> dict:
    """``{(receiver, method): entries}``: every call the composition declares
    as an inverse (`undo`) or a compensation (`compensate`), at a step or on an
    extern, with the descriptor `entry` each is registered as (issue #3149).
    This is the whole set of calls a discharge descriptor may name: a WAL line
    naming anything else was not written by this composition's runtime."""
    from ._paths import python_backend_emitter  # noqa: PLC0415
    # the emitter's own rule for the (receiver, method) a descriptor records
    named = python_backend_emitter().named_call_target
    declared = {name: set(entries) for name, entries in _RUNTIME_INVERSES.items()}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                name = named(value) if key in _ENTRY_OF_KEY else None
                if name is not None:
                    declared.setdefault(name, set()).add(_ENTRY_OF_KEY[key])
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
    walk(ir)
    return {name: frozenset(entries) for name, entries in declared.items()}


def declared_deferred(ir: dict) -> frozenset:
    """``{(receiver, method)}`` for every deferred emission the composition
    declares: a ``deferred`` extern, which the emitter enqueues under its own
    name as both receiver and method (issue #3234). This is the whole set of
    calls a ``deferred-emission`` record may name."""
    from .session_commit import deferred_extern_names  # noqa: PLC0415
    return frozenset((name, name) for name in deferred_extern_names(ir)
                     if isinstance(name, str))


def undeclared_deferred(deferred: frozenset, descriptor: dict) -> bool:
    """Whether a ``deferred-emission`` ``descriptor`` names a call the
    composition does not declare as a deferred extern (issue #3234)."""
    call = descriptor.get("call") or {}
    return (call.get("receiver"), call.get("method")) not in deferred


def undeclared_inverse(declared: dict, call: dict) -> bool:
    """Whether ``call`` (a `shared` grant's inverse) names a call the
    composition does not declare as an inverse or a compensation (issue
    #3234). A grant carries no `entry`, so only the name is checked."""
    return (call.get("receiver"), call.get("method")) not in declared


def undeclared_call(declared: dict, descriptor: dict) -> bool:
    """Whether ``descriptor`` names a call the composition does not declare as
    an inverse or compensation, or (for a discharge descriptor) declares as the
    other kind of entry: a compensation replayed as a transactional inverse, or
    the reverse. A legacy boundary inverse (an `effect` record) is a
    transactional entry by construction, so only its name is checked."""
    call = descriptor.get("call") or {}
    entries = declared.get((call.get("receiver"), call.get("method")))
    if not entries:
        return True
    if descriptor.get("record") == "effect":
        return False
    return descriptor.get("entry") not in entries


def _segments(wal: dict) -> list:
    """The log's openings, in order. The header opens it; every later opening
    (a `--watch` reload, or a later run reusing the file, #641/#642) writes a
    `generation` record naming its own composition digest and the first seq it
    owns."""
    header = wal.get("header") or {}
    segments = [{"opening": 1, "generation": header.get("generation"),
                 "fromSeq": 0, "composition": header.get("composition")}]
    for record in wal.get("records") or []:
        if record.get("record") == "generation":
            segments.append({"opening": len(segments) + 1,
                             "generation": record.get("generation"),
                             "fromSeq": record.get("fromSeq") or 0,
                             "composition": record.get("composition")})
    return segments


def _open_grants(wal: dict) -> dict:
    """``{handle: (grant, segment)}`` for the latest `shared-grant` of every
    handle with no `shared-complete`. A grant carries no seq, so its opening is
    the last one written before it in the file."""
    segments = _segments(wal)
    opening = 0
    latest: dict = {}
    completed: set = set()
    for record in wal.get("records") or []:
        kind = record.get("record")
        current = segments[opening]
        if kind == "generation":
            opening += 1   # `_segments` lists the openings in this same order
        elif kind == "shared-grant":
            latest[record.get("handle")] = (record, current)
        elif kind == "shared-complete":
            completed.add(record.get("handle"))
    return {h: v for h, v in latest.items() if h not in completed}


def _segment_of(segments: list, seq: Any) -> dict:
    owner = segments[0]
    for segment in segments:
        if isinstance(seq, int) and seq >= segment["fromSeq"]:
            owner = segment
    return owner


def _label(segment: dict) -> str:
    return (f"generation {segment['generation']} (opening {segment['opening']} "
            f"of this log, from seq {segment['fromSeq']})")


def _provider_closure(ir: dict, keys: set) -> list:
    """The component names to boot so every key in ``keys`` has a live
    provider: each component that provides one, and transitively whatever
    those require. Load order is the composition's own."""
    components = ir.get("components") or []
    providers: dict = {}
    for comp in components:
        for key in comp.get("provides") or {}:
            providers.setdefault(key, comp["name"])
    wanted: set = set()
    pending = list(keys)
    while pending:
        key = pending.pop()
        name = providers.get(key)
        if name is None or name in wanted:
            continue
        wanted.add(name)
        comp = next(c for c in components if c["name"] == name)
        pending.extend((comp.get("requires") or {}).keys())
    order = (ir.get("manifest") or {}).get("loadOrder") or [
        c["name"] for c in components]
    return [name for name in order if name in wanted]


def _sub_composition(ir: dict, names: list) -> dict:
    """``ir`` restricted to the components in ``names``."""
    from .fault import subset_composition  # noqa: PLC0415 - one subsetter
    keep = set(names)
    return subset_composition(ir, lambda name: name in keep)


class CompositionWorld(World):
    """The composition's own binding, as the `World` recover replays against.

    Build it with :func:`bind`, use it as a context manager so the providers it
    booted are torn down, and hand it to :func:`revl.recovery.recover`."""

    kind = WORLD_REAL
    #: recover hands this world the discharge-descriptor family as one batch
    replays_descriptors = True
    #: it makes no generic `apply_inverse` / `reissue` call: every family it
    #: performs goes to a runtime entry point, below
    re_issues_calls = False
    #: owed deferred emissions: `runtime.reissue_deferred`
    reissues_deferred = True
    #: `shared` grants' inverses: `runtime.reclaim_shared`
    reclaims_shared = True

    def __init__(self, *, files: list, digest: str, module: Any, runtime: Any,
                 wal_path: str, services: dict, booted: list,
                 provider_session: Any, cleanup: list,
                 foreign: Optional[dict] = None,
                 foreign_handles: Optional[dict] = None,
                 refused: Optional[dict] = None,
                 declared: dict, deferred: frozenset = frozenset()) -> None:
        self.files = list(files)
        self.digest = digest
        self.module = module
        self.runtime = runtime
        self.wal_path = wal_path
        self.services = services
        self.booted = list(booted)
        self._provider_session = provider_session
        self._cleanup = cleanup
        #: seq -> the log opening (generation) that wrote it, for every open
        #: call a different composition wrote. Never handed to the runtime.
        self.foreign = dict(foreign or {})
        #: the same, for `shared` grants (keyed by handle: a grant has no seq)
        self.foreign_handles = dict(foreign_handles or {})
        #: key -> {component, crossings}: a required-service key whose
        #: provider recover will not boot, because its activation (or that of
        #: a component it requires) crosses the boundary and booting it would
        #: cross again. Calls through such a key are declined, by name.
        self.refused = dict(refused or {})
        #: (receiver, method) -> entries, see `declared_inverses`: the only
        #: calls a discharge descriptor is handed to the runtime for
        self.declared = dict(declared)
        #: {(receiver, method)}, see `declared_deferred`: the only calls a
        #: `deferred-emission` record is re-fired for
        self.deferred = frozenset(deferred)

    def describe(self) -> dict:
        """What the verdict says about the binding it ran through."""
        return {"composition": self.files, "digest": self.digest,
                "booted": self.booted,
                "refused": [{"key": key, **why}
                            for key, why in sorted(self.refused.items())],
                "otherGenerations": sorted(
                    {_label(seg) for seg in self.foreign.values()}
                    | {_label(seg) for seg in self.foreign_handles.values()})}

    def declined(self, seq: Any, receiver: Any) -> Optional[str]:
        """The outcome for a call this binding will not make, or ``None``.
        ``other-generation``: another composition wrote it.
        ``would-reactivate``: its receiver's provider was not booted, because
        booting it runs an activation that crosses the boundary again."""
        if seq in self.foreign or seq in self.foreign_handles:
            return "other-generation"
        if receiver in self.refused:
            return "would-reactivate"
        return None

    def _split(self, items: list, ident, receiver) -> tuple:
        mine, outcome = [], {}
        for item in items:
            state = self.declined(ident(item), receiver(item))
            if state is None:
                mine.append(item)
            else:
                outcome[ident(item)] = state
        return mine, outcome

    def _calls(self, descriptors: list) -> tuple:
        return self._split(descriptors, lambda d: d.get("seq"),
                           lambda d: (d.get("call") or {}).get("receiver"))

    def replay_descriptors(self, descriptors: list) -> dict:
        """The runtime's outcomes for the calls this binding makes, and the
        :meth:`declined` outcome for each call it does not hand over."""
        mine, outcome = self._calls(descriptors)
        # issue #3149: the runtime resolves a call's name to any callable the
        # emitted module binds, so a descriptor naming a forward extern (or a
        # compensation recorded as a transactional inverse) is refused here,
        # never handed over
        for descriptor in [d for d in mine if undeclared_call(self.declared, d)]:
            mine.remove(descriptor)
            outcome[descriptor.get("seq")] = "undeclared"
        if mine:
            outcome.update(self.runtime.replay_descriptors(
                self.module, self.wal_path, mine, services=self.services))
        return outcome

    def reissue_deferred(self, descriptors: list) -> dict:
        """Owed deferred emissions through the runtime's own flush
        (`runtime.reissue_deferred`): `flushed` or `flush-residue` per seq. A
        declined call is not fired."""
        mine, outcome = self._calls(descriptors)
        # issue #3234: the runtime resolves the call's name to any callable
        # the emitted module binds, so a record naming anything but a deferred
        # extern the composition declares is refused here, never fired
        for descriptor in [d for d in mine
                           if undeclared_deferred(self.deferred, d)]:
            mine.remove(descriptor)
            outcome[descriptor.get("seq")] = "undeclared"
        if mine:
            outcome.update(self.runtime.reissue_deferred(
                self.module, self.wal_path, mine, services=self.services))
        return outcome

    def reclaim_shared(self, grants: list) -> dict:
        """`shared` grants' inverses through `runtime.reclaim_shared`, which
        writes the handle's `shared-reclaim-fence` before and `shared-complete`
        after. A declined grant is not reclaimed."""
        mine, outcome = self._split(
            grants, lambda g: g.get("handle"),
            lambda g: (g.get("inverse") or {}).get("receiver"))
        # issue #3234: a grant's inverse is a call the composition declares
        for grant in [g for g in mine
                      if undeclared_inverse(self.declared, g.get("inverse") or {})]:
            mine.remove(grant)
            outcome[grant.get("handle")] = "undeclared"
        if mine:
            outcome.update(self.runtime.reclaim_shared(
                self.module, self.wal_path, mine, services=self.services))
        return outcome

    def generation_note(self, seq: Any) -> str:
        segment = self.foreign.get(seq, self.foreign_handles.get(seq))
        if segment is None:
            return ""
        return (f"written by {_label(segment)}, composition "
                f"{segment['composition'] or '(no digest)'}; recover it with "
                f"that composition")

    def reactivation_note(self, receiver: Any) -> str:
        why = self.refused.get(receiver)
        if why is None:
            return ""
        return (f"reaching `{receiver}` needs {why['component']}, and booting "
                f"it runs its activation again, which crosses "
                f"{', '.join(why['crossings'])}; recover will not make those "
                f"crossings a second time")

    # The referent bookkeeping `DictWorld` keeps is a model's; the real world
    # has nothing to seed and cannot enumerate what is still out there.
    def present(self, referent: str) -> bool:
        return False

    def seed(self, referent: str, value: Any = True) -> None:
        return None

    def remaining(self) -> list:
        return []

    def close(self) -> None:
        session, self._provider_session = self._provider_session, None
        try:
            if session is not None and session.loaded:
                session.unload()
        finally:
            while self._cleanup:
                self._cleanup.pop()()

    def __enter__(self) -> "CompositionWorld":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()


def _mismatch(segment: dict, digest: str, named: str) -> str:
    recorded = segment["composition"]
    if recorded is None:
        return (f"{_label(segment)} carries no composition digest, so recover "
                f"cannot tell whether {named} wrote it (a log written before "
                f"issue #1477, or opened without an IR)")
    return (f"{named} is not the composition that wrote {_label(segment)}: "
            f"the log records {recorded}, {named} compiles to {digest}")


def plan_generations(wal: dict, digest: str, files: list) -> dict:
    """Which of the log's open calls this composition may make.

    Every opening of the log names the composition that wrote it. An open call
    is replayed only through its own opening's composition. Returns
    ``{seq: segment}`` for the open calls another composition wrote, which the
    binding refuses call by call. Raises :class:`CompositionMismatch`, naming
    each opening, when the composition wrote none of the open calls, or, with
    nothing open, is not the composition of the log's latest opening."""
    named = ", ".join(files)
    segments = _segments(wal)
    calls = _open_calls(wal.get("records") or [])
    owners = {seq: _segment_of(segments, seq) for seq in calls}
    mine = {seq for seq, seg in owners.items() if seg["composition"] == digest}
    if calls and not mine:
        opened = {seg["opening"]: seg for seg in owners.values()}
        reasons = "; ".join(_mismatch(opened[k], digest, named)
                            for k in sorted(opened))
        raise CompositionMismatch(
            f"{named} wrote none of this WAL's open calls: {reasons}. Recover "
            f"each generation with its own composition; recovering through a "
            f"different one would replay the log's calls against the wrong "
            f"host bodies.")
    if not calls and segments[-1]["composition"] != digest:
        raise CompositionMismatch(
            _mismatch(segments[-1], digest, named) + ". Recovering through a "
            "different composition would replay the log's calls against the "
            "wrong host bodies.")
    return {seq: seg for seq, seg in owners.items() if seq not in mine}


def check_digest(wal: dict, digest: str, files: list) -> None:
    """Refuse unless this composition wrote the log (see
    :func:`plan_generations`)."""
    plan_generations(wal, digest, files)


def compile_composition(files: list) -> tuple:
    """``(ir, digest)`` for ``files``, digested exactly as a WAL header's
    `composition` is (`replay.composition_digest`)."""
    from .compiler import compile_files  # noqa: PLC0415
    from .errors import RevlError  # noqa: PLC0415

    try:
        ir = compile_files(list(files))
    except RevlError as error:
        raise RecoveryError(f"cannot compile {', '.join(files)}: {error}") from None
    return ir, _replay_module().composition_digest(ir)


def emit_unactivated(ir: dict, config: dict, cleanup: list) -> tuple:
    """``(module, runtime)``: the composition's emitted module, loaded through
    the driver's own plug seam (extern config, bound secrets) and NOT
    activated. Forgetting the module is pushed onto ``cleanup``."""
    from .mcp.session import SessionError, _backend  # noqa: PLC0415
    from .refusal import refusals  # noqa: PLC0415
    from .run import _Driver  # noqa: PLC0415

    try:
        emit, runtime, Context, FiberState = _backend()
    except SessionError as error:
        raise RecoveryError(str(error)) from None
    driver = _Driver(ir, config, emit, runtime, Context, FiberState)
    try:
        module = driver._emit_module(ir)
    except refusals(emit) as refusal:
        # the emitter's own refusal is an answer (issue #1406), not a crash:
        # `revl recover` reports a RecoveryError, an emitter fault stays loud
        raise RecoveryError(
            f"the py emitter refused this composition: {refusal}") from None
    name = module.__name__

    def _forget_module() -> None:
        if sys.modules.get(name) is module:
            del sys.modules[name]
    cleanup.append(_forget_module)
    return module, runtime


def open_keys(wal: dict, foreign: dict, grants: dict, foreign_handles: dict, *,
              declared: Optional[dict] = None,
              deferred: Optional[frozenset] = None) -> set:
    """The required-service keys this composition's open calls and open
    `shared` grants call through.

    With ``declared`` (`declared_inverses`) and ``deferred``
    (`declared_deferred`), a call or grant naming a call the composition does
    not declare counts for no key: the binding refuses it (`undeclared`), so it
    must not make recover boot a provider either (issue #3234)."""
    checked = declared is not None
    deferred = deferred or frozenset()

    def named(kind: str, call: dict) -> bool:
        name = (call.get("receiver"), call.get("method"))
        if not checked:
            return True
        return name in deferred if kind == "deferred-emission" else name in declared

    keys = {call.get("receiver")
            for seq, (kind, call) in _open_records(wal["records"]).items()
            if seq not in foreign and call.get("receiver") is not None
            and named(kind, call)}
    keys |= {(g.get("inverse") or {}).get("receiver")
             for h, (g, _seg) in grants.items()
             if h not in foreign_handles
             and (g.get("inverse") or {}).get("receiver") is not None
             and (not checked
                  or undeclared_inverse(declared, g.get("inverse") or {}) is False)}
    return keys


def _without_provided_bodies(node: Any) -> Any:
    """``node`` with every `provide` step's method bodies removed, and every
    `compensate` expression: neither runs when a component activates."""
    if isinstance(node, list):
        return [_without_provided_bodies(n) for n in node]
    if not isinstance(node, dict):
        return node
    out = {k: _without_provided_bodies(v) for k, v in node.items()
           if k != "compensate"}
    if node.get("step") == "provide":
        out["methods"] = []
    return out


def activation_crossings(ir: dict, name: str) -> list:
    """What component ``name`` crosses when it boots: every non-pure extern its
    activation body reaches (directly or through functions), and every
    emission method of a required service it calls. Read with `revl audit`'s
    own boundary walk (`boundary._boundary`) over the component's body with its
    provided methods and compensations removed, since booting runs neither.
    Teardown-position crossings stay in: recover unloads what it boots."""
    from .boundary import _boundary  # noqa: PLC0415

    comp = next(c for c in ir.get("components") or [] if c["name"] == name)
    stripped = {**comp, "body": _without_provided_bodies(comp.get("body") or [])}
    report = _boundary({**ir, "components": [stripped]}).get(name) or {}
    crossed = {e["name"] for e in report.get("externs") or []
               if e.get("class") != "pure"}
    crossed |= set(report.get("emissions") or [])
    return sorted(crossed)


def reactivation_refusals(ir: dict, keys: set) -> dict:
    """``{key: {component, crossings}}`` for each key whose provider recover
    must not boot: booting a provider runs its activation, and the activation
    of each component it requires, so any crossing among them would be made a
    second time. The WAL already holds the first."""
    refused: dict = {}
    for key in sorted(keys):
        for name in _provider_closure(ir, {key}):
            crossings = activation_crossings(ir, name)
            if crossings:
                refused[key] = {"component": name, "crossings": crossings}
                break
    return refused


def _valueless(error: Exception) -> str:
    """A config refusal up to what the table supplies, which can repeat a value."""
    said, cut, _ = getattr(error, "message", str(error)).partition(" but the host config")
    said = said.removeprefix("cannot load: ")
    return said + (", and the --config table supplies something else" if cut else "")


def _nested_config_notes(ir: dict, component: str, path: str, value: Any,
                         declared: str | None) -> list[str]:
    """Notes for a supplied config value that does not fit INSIDE its
    declared type — inside a record, a variant payload, a list or a map
    (issue #4294). The boot refusal (`_unbootable`) sees a top-level field's
    shape but not into its parts, so a nested misfit was either used
    verbatim or surfaced only as a failed compensation, naming neither the
    call nor the field.

    Each note names the component and the field path (`b.w`; a variant
    payload keeps its field's own path, `p`) and the declared type, never
    the value and never a map key — a config field may be a credential. The
    top-level field's own shape is left to the boot refusal, which already
    names it; a scalar whose surface type this walk cannot name, and a type
    `types` does not resolve, are let through, as `config_misfit` lets
    them. These are notes, not refusals: which compensations run does not
    change (`revl run` does not check these values either)."""
    from .lower import _config_default_type  # noqa: PLC0415
    from .typecheck import (compatible, parse_type, substitute,  # noqa: PLC0415
                            _CONFIG_DATA_CONTAINERS, _CONFIG_DATA_SCALARS)

    types = ir.get("types") or {}
    notes: list[str] = []

    def note(at: str, said: str) -> None:
        notes.append(f"config field `{at}` of `{component}` {said}")

    def walk(value: Any, declared: str | None, at: str, nested: bool) -> None:
        head, args = parse_type(declared or "")
        if head in ("Opt", "Secret") and args:
            if value is None and head == "Opt":
                return
            walk(value, args[0], at, nested)
            return
        entry = types.get(head) or {}
        if not entry and head not in _CONFIG_DATA_SCALARS | _CONFIG_DATA_CONTAINERS:
            return                      # unresolvable: let through
        bind = dict(zip(entry.get("params") or [], args))
        if value is None:
            if nested and head != "Unit":
                note(at, f"is `null`, which does not fit `{declared}`")
            return
        if isinstance(value, list):
            if head == "List" and args:
                for item in value:
                    walk(item, substitute(args[0], bind), at, True)
            elif nested:
                note(at, f"supplies a list, which does not fit `{declared}`")
            return
        if not isinstance(value, dict):
            actual = _config_default_type(value)
            if nested and actual is not None and not compatible(declared, actual):
                note(at, f"does not fit its declared type `{declared}`")
            return
        if head == "Map" and len(args) == 2:
            for item in value.values():
                walk(item, substitute(args[1], bind), at, True)
            return
        if entry.get("kind") == "record":
            for name, ftype in (entry.get("fields") or {}).items():
                ftype = substitute(ftype, bind)
                if name in value:
                    walk(value[name], ftype, f"{at}.{name}", True)
                elif parse_type(ftype)[0] != "Opt":
                    # a supplied record's missing field is nested by
                    # construction, so it is noted at any depth
                    note(f"{at}.{name}", f"is missing, declared `{ftype}`")
            return
        if entry.get("kind") == "variant" or (head == "Result" and len(args) == 2):
            cases = entry.get("cases") or (
                [{"name": "Ok", "payload": args[0]},
                 {"name": "Err", "payload": args[1]}]
                if head == "Result" and len(args) == 2 else [])
            case = next((c for c in cases
                         if c.get("name") == value.get("$kind")), None)
            if case is None:
                if nested:
                    note(at, f"supplies a variant tag no case of `{declared}`"
                             " declares")
                return
            payload = case.get("payload")
            if payload:
                if "$value" in value:
                    # the payload is inside the supplied value, so its own
                    # shape is nested by construction — noted at any depth
                    walk(value["$value"], substitute(payload, bind), at, True)
                elif nested:
                    note(at, f"is missing the `{case.get('name')}` payload,"
                             f" declared `{payload}`")
            return
        if nested:
            note(at, f"supplies a table, which does not fit `{declared}`")

    walk(value, declared, path, False)
    return notes


def config_notes(ir: dict, config: dict, booted: list) -> list:
    """What a run could object to in a `--config` table and recovery, which
    boots only ``booted``, does not refuse (issue #4185): each names a
    component, an extern or a field, never a value."""
    from .run import _boot_component, _config_externs  # noqa: PLC0415

    components = {c["name"]: c for c in ir.get("components") or []}
    externs = {e["name"]: e for e in _config_externs(ir)}
    unknown = "this composition has no component or config extern of that name"
    notes = [f"the --config table for `{name}` was not used: "
             + ("recovery does not boot that component" if name in components else unknown)
             for name in config if name not in booted and name not in externs]
    # not a spawned template, a boot component or a row's: their config comes
    # from the spawner, from `revl run --env` and from the row
    placed = {row.get("component") for row in (ir.get("rows") or {}).get("rows") or []}
    placed |= {*booted, (_boot_component(ir) or {}).get("name")}
    started = set((ir.get("manifest") or {}).get("loadOrder") or []) - placed
    for name, unit in [*components.items(), *externs.items()]:
        table, fields = config.get(name, {}), unit.get("config") or []
        if name in started or unit is externs.get(name):
            notes += [f"`{name}` is missing required config `{f['name']}`" for f in fields
                      if f.get("default") is None and f["name"] not in table]
    for name in externs:
        table, fields = config.get(name, {}), {f["name"] for f in externs[name]["config"]}
        notes += [f"`{f}` is not a config field of `{name}`" for f in table if f not in fields]
        notes += [f"config field `{f}` of `{name}` does not fit its type"
                  for f in _misfits({**ir, "components": [externs[name]]}, config, externs[name])]
    # issue #4294: a wrong value INSIDE a record or variant of a booted
    # component's table. The boot refusal sees only the top-level field's
    # shape, so a nested misfit was used verbatim or surfaced only as a
    # failed compensation; these are notes, and which compensations run
    # does not change.
    for name in booted:
        comp = components.get(name)
        if comp is None:
            continue
        table = config.get(name) or {}
        for field in comp.get("config") or []:
            if field.get("name") in table:
                notes += _nested_config_notes(ir, name, field["name"],
                                              table[field["name"]],
                                              field.get("type"))
    return notes


def _misfits(ir: dict, config: dict, unit: dict) -> dict:
    """``{field: what is wrong}`` for each value ``config`` gives ``unit``, a
    component or an extern, that the admission of a run refuses."""
    from .errors import RevlError  # noqa: PLC0415
    from .mcp.session import Session, SessionError  # noqa: PLC0415

    name, session, found = unit["name"], Session(), {}
    given = config.get(name, {})
    for field in [f for f in unit.get("config") or [] if f["name"] in given]:
        own = {name: {field["name"]: given[field["name"]]}}
        for wrong, spec in ((f"expects {field['type']}", {**field, "bound": None}),
                            ("is outside its declared bounds", field)):
            alone = [{**c, "config": [spec]} for c in ir["components"] if c is unit]
            try:
                session._admit_host_config({**ir, "components": alone}, own)
            except (RevlError, SessionError):   # its text can hold a variant's tag
                found[field["name"]] = wrong
                break
    return found


def _reaching(ir: dict, names: set) -> set:
    """``names``, and every function and component whose body mentions one of
    them, called or passed as a value, directly or through others that do. A
    mention on a branch not taken counts too."""
    from .gate import _ir_referenced_names  # noqa: PLC0415

    bodies: dict = {}
    for unit in [*(ir.get("functions") or []), *ir["components"]]:
        _ir_referenced_names(unit.get("body"), bodies.setdefault(unit["name"], set()))
    reached, size = set(names), 0
    while size != len(reached):
        size = len(reached)
        reached |= {name for name, said in bodies.items() if said & reached}
    return reached


def _unbootable(ir: dict, module: Any, config: dict, wanted: list) -> dict:
    """``{component: [problem]}`` for each of ``wanted`` whose table the
    admission of a run refuses, or that reaches an extern whose table it
    refuses, so that no compensation runs with such a value."""
    from .errors import RevlError  # noqa: PLC0415
    from .mcp.session import Session, SessionError  # noqa: PLC0415
    from .run import _config_externs, _decode_wire_config, component_config  # noqa: PLC0415
    from bridge import _decode_value  # noqa: PLC0415 (on sys.path once emitted)

    misfits = {e["name"]: _misfits(ir, config, e) for e in _config_externs(ir)}
    reach = {name: _reaching(ir, {name}) for name in misfits if misfits[name]}
    problems: dict = {}
    for comp in [c for c in ir["components"] if c["name"] in wanted]:
        name, wrong = comp["name"], _misfits(ir, config, comp)
        table = component_config(ir, config, name)
        try:
            _decode_wire_config(table, module)
        except TypeError:   # a variant's tag with no case, or not its payload
            for field in comp.get("config") or []:
                try:
                    _decode_value(table.get(field["name"]), module)
                except TypeError:
                    wrong[field["name"]] = f"expects {field['type']}"
        schema = (getattr(module, name, None) or {}).get("Config")
        issues = schema._resolve(table)[2] if schema else []
        issues += [f'config field "{field}" {said}' for field, said in wrong.items()]
        issues += [f'config field "{field}" of extern `{extern}` does not fit its type'
                   for extern in reach if name in reach[extern] for field in misfits[extern]]
        try:
            if not issues and name in config:
                Session()._admit_host_config(ir, {name: config[name]})
        except (RevlError, SessionError) as error:
            issues = [_valueless(error)]
        if issues:
            problems[name] = list(dict.fromkeys(issues))
    return problems


def _declared_only(ir: dict, config: dict, wanted: list) -> dict:
    """``config`` without the fields a component of ``wanted`` does not declare,
    each noted: `revl run --placement` takes them, and they reach no body."""
    config = dict(config)
    for comp in [c for c in ir["components"] if c["name"] in wanted and c["name"] in config]:
        name, known = comp["name"], {f["name"] for f in comp.get("config") or []}
        for field in config[name].keys() - known:
            print(f"note: `{field}` is not a config field of `{name}`", file=sys.stderr)
        config[name] = {f: v for f, v in config[name].items() if f in known}
    return config


def _withhold(ir: dict, module: Any, config: dict) -> None:
    """Take out of ``module`` each extern whose own table does not fit and each
    `fn` that reaches one. A compensation that names it is then `unresolved`:
    refused before it starts, never part of the way through."""
    from .run import _config_externs  # noqa: PLC0415

    misfit = {e["name"] for e in _config_externs(ir) if _misfits(ir, config, e)}
    if not misfit:
        return
    misfit = _reaching(ir, misfit) - {c["name"] for c in ir["components"]}
    for name in misfit & vars(module).keys():
        delattr(module, name)
    print(f"note: recovery does not call {', '.join(f'`{n}`' for n in sorted(misfit))}: "
          f"correct the --config table and run it again", file=sys.stderr)


def _report_unbootable(ir: dict, problems: dict, lost: list) -> None:
    from .run import _boot_component  # noqa: PLC0415
    for name, issues in problems.items():
        print(f"error: `{name}` cannot boot: {'; '.join(issues)}", file=sys.stderr)
    print(f"What recovery owes through {', '.join(f'`{key}`' for key in lost)} stays "
          f"undone. Correct the --config table and run recover again.", file=sys.stderr)
    boot = (_boot_component(ir) or {}).get("name")
    if boot in problems:
        print(f"`{boot}` is the boot component: the values the run was given with "
              f"--env go in the --config table, under `{boot}`.", file=sys.stderr)


def boot_providers(ir: dict, module: Any, keys: set, config: dict, *,
                   placed: bool = False) -> tuple:
    """``(session, booted, services)``: the components that provide ``keys``,
    and what they require, booted as a composition of their own. Booting a
    provider runs its activation, which is why the verdict names each one. A key
    that needs a component whose config does not fit has no service: its calls
    are residue, and the others run. ``placed`` says the run was a placement."""
    from .mcp.session import Session, SessionError  # noqa: PLC0415

    wanted = _provider_closure(ir, keys)
    for note in config_notes(ir, config, wanted):
        print(f"note: {note}", file=sys.stderr)
    if placed:
        config = _declared_only(ir, config, wanted)
    problems = _unbootable(ir, module, config, wanted)
    if wanted:   # a recovery that boots nothing calls them, as it always has
        _withhold(ir, module, config)
    lost = [key for key in sorted(keys) if problems.keys() & _provider_closure(ir, {key})]
    if lost:
        _report_unbootable(ir, problems, lost)
    booted = _provider_closure(ir, keys - set(lost))
    if not booted:
        return None, [], {}
    session = Session()
    session._admit_host_config = lambda ir, _config: ir   # `_unbootable` has asked
    try:
        session.load(_sub_composition(ir, booted), config)
    except Exception as error:
        if session.loaded:
            session.unload()
        if isinstance(error, SessionError):
            raise RecoveryError(
                f"cannot boot the providers {', '.join(booted)} the WAL's "
                f"descriptors call through: {error}") from None
        raise
    services = {}
    for key in sorted(keys):
        provider = session._driver.root.get(key)
        if provider is not None:
            services[key] = provider
    return session, booted, services


def plan_wal(wal_path: str, digest: str, files: list) -> tuple:
    """``(wal, foreign, grants, foreign_handles)`` for one WAL checked against
    this composition (see :func:`plan_generations`)."""
    from .wal import read_wal  # noqa: PLC0415

    wal = read_wal(wal_path)
    foreign = plan_generations(wal, digest, list(files))
    grants = _open_grants(wal)
    foreign_handles = {h: seg for h, (_g, seg) in grants.items()
                       if seg["composition"] != digest}
    return wal, foreign, grants, foreign_handles


def bind(files: list, wal_path: str, *, config: Optional[dict] = None) -> CompositionWorld:
    """Compile ``files``, check them against the WAL at ``wal_path``, load
    their emitted module without activating it, and boot the providers the
    open descriptors call through. Raises :class:`CompositionMismatch` for a
    log the composition did not write, and `RecoveryError` for a composition
    that cannot be bound."""
    ir, digest = compile_composition(files)
    wal, foreign, grants, foreign_handles = plan_wal(wal_path, digest, files)
    config = dict(config or {})
    cleanup: list = []
    module, runtime = emit_unactivated(ir, config, cleanup)
    declared, deferred = declared_inverses(ir), declared_deferred(ir)
    keys = open_keys(wal, foreign, grants, foreign_handles,
                     declared=declared, deferred=deferred)
    refused = reactivation_refusals(ir, keys)
    try:
        session, booted, services = boot_providers(
            ir, module, keys - set(refused), config)
    except Exception:
        while cleanup:
            cleanup.pop()()
        raise
    return CompositionWorld(files=list(files), digest=digest, module=module,
                            runtime=runtime, wal_path=wal_path,
                            services=services, booted=booted,
                            provider_session=session, cleanup=cleanup,
                            foreign=foreign, foreign_handles=foreign_handles,
                            refused=refused, declared=declared, deferred=deferred)

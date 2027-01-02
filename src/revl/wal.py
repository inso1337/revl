"""The tier-agnostic write-ahead-log core (roadmap item 322, Slice 1).

Crash recovery (`revl recover`, :mod:`revl.recovery`) reads a durable WAL and
proves a way back. Until item 322 the reader lived on the py backend
(``backends/python/replay.py``'s :class:`WriteAheadLog`), so ``recover`` could
only read a WAL the *in-process py driver* wrote. But the WAL is JSON Lines —
one header line, one line per record, a terminal marker — and nothing about
reading it back is py-specific. This module is that reader plus the schema
constants, factored OUT of the py backend so recover reads a WAL produced by
ANY tier's runtime, py or a rust/go/java/wasm subprocess.

The split, precisely:

* the py in-process driver keeps WRITING through ``replay.WriteAheadLog`` exactly
  as before — byte-identical, the py recovery/replay/wal tests are the guard;
* the READ side and the schema constants live here, and both ``recover`` and the
  py writer agree on them (``test_wal_core_agrees_with_py_replay`` pins the
  agreement so the two copies can never silently drift);
* a non-py tier (go first, item 322 Slice 1) writes the SAME JSON Lines schema
  from its subprocess into a host-visible WAL file; recover reads it here with
  no py backend on the path at all.

The record schema a durable WAL speaks (all a tier must emit to be recoverable):

* ``header``            — ``{walVersion, generation, guarantee}``, first line.
* ``discharge-descriptor`` — ``{seq, entry, call:{receiver,method,args},
  origin, witness, idempotency}``; the re-issuable named call for one
  ``transactional`` inverse or one ``compensation`` (items 243/247). This is the
  record a non-py tier writes at REGISTRATION so a fresh process can re-issue it.
* ``discharge``         — ``{discharged:[seq...]}``; the commit-path proof that
  those seqs were committed (transactional) or discharged (compensation). Its
  presence makes recover SKIP the seq — a committed transaction is never rolled
  back.
* ``effect``            — the legacy per-step boundary record the py timeline
  writes; a non-py tier need not emit it (the descriptor path is enough).
* ``commit-approved`` / ``deferred-emission`` / ``flushed`` / ``flush-residue``
  / ``aborted`` — the item 245 session-commit records; py-only for now, read
  here uniformly so a tier that later emits them is handled with no reader change.
* ``model-decision``     — ``{component, stepIndex, outcome, llm}``; one model
  completion made durable at its crossing (item 250 Slice 3a), keyed on the
  completion's own ``effect`` record. ``llm`` is the trace hop's payload
  (model, tokens, cost, latency bracket, attempts against the ceiling, each
  with its provenance); no prompt or response text, no digest. Present only
  for a crossing that carried a completion; consumes no seq. Recovery ignores
  it (it names a fact, not an effect); :func:`model_decisions` indexes it for
  the offline branch surface.
  Since item 517 Slice 2 it may also carry ``evidence`` — one sealed
  ``revl.model-decision`` object (`revl.model_evidence`), the provider's signed
  account of the same crossing, which is what lets `revl replay` reconstruct
  the decision from the artifact alone — or ``evidenceRefused``
  (``{link, reason}``) when a run that engaged sealing could not seal this
  crossing. Both are ABSENT by default, so a run that never engaged evidence
  writes the Slice-3a record unchanged and "not sealed" never reads as
  "sealed and refused". They ride ON this record rather than on a record of
  their own, so the ``(component, stepIndex)`` index below reaches the
  observation and the account together and no second correlation exists.
* ``determinism`` — ``{seed, clock}``; the RNG seed and clock readings a run
  recorded (issue #2713). Absent by default, so a WAL written before the record
  existed is byte-identical and a re-run can say the determinism was never
  captured instead of assuming one. Consumes no seq: it names a fact, not an
  effect. :func:`determinism` reads it for `revl simulate swap`.
* ``activation-complete`` — the terminal marker. Its PRESENCE is roll-forward,
  its ABSENCE (the crash) is roll-back. The whole decision, scoped to the
  OPENING it belongs to: a ``generation`` record starts a later opening, whose
  crash must not borrow an earlier opening's marker (issue #3147).
"""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import json
import os
import sys
import tempfile
import uuid
import warnings
from dataclasses import dataclass
from typing import Optional

from ._paths import backends_root

#: The on-disk WAL format version. Bump only on a breaking schema change; the
#: header carries it so a reader can refuse a version it does not understand.
WAL_VERSION = 1

#: The versions this reader understands. A WAL whose header names anything else
#: is refused rather than read as if current (item 413). Extend this set, never
#: replace :data:`WAL_VERSION`, if a future reader stays backward compatible.
SUPPORTED_WAL_VERSIONS = frozenset({WAL_VERSION})


class WALIntegrityError(RuntimeError):
    """A WAL failed an integrity gate on read (item 413).

    Raised for a header version this reader does not support, or for MID-FILE
    corruption (a torn or unparseable line with valid records after it). It is
    deliberately NOT raised for a torn TRAILING line, which is the expected
    crash-interrupted-write case recovery exists to tolerate. Raising fails
    CLOSED: a corrupt or version-mismatched WAL stops recovery loudly instead of
    silently dropping records (a dropped ``discharge`` would replay a committed
    transaction's rollback; a dropped ``flushed`` would re-owe a fired emission).

    The gate never reads back approval or grant records, so authority injection
    stays structurally impossible; it only protects the cleanup path's integrity.
    """


class PlacementIndexNotAWAL(WALIntegrityError):
    """The file is a placement run's index (`revl run --placement --wal`),
    not a WAL (issue #1477). Read as a WAL it has no records, and a reader
    would report a crashed placement as clean. `revl recover --wal` reads the
    index itself and recovers every process WAL it names."""


#: The single sentence recovery is allowed to claim. Deliberately narrow. Kept
#: byte-identical to ``replay.WAL_GUARANTEE`` (pinned by a test) because it is
#: written verbatim into every WAL header, py or non-py.
WAL_GUARANTEE = (
    "the WAL records each committed effect's step identity, boundary "
    "classification and inverse DESCRIPTOR (not its closure). On restart, "
    "recovery runs the reconstructible boundary inverses newest-first (LIFO); "
    "in-process inverses are moot (their captured memory died with the "
    "process) and closure-only boundary inverses are reported as residue, "
    "never silently claimed to have run."
)


def header_record(generation: int = 1) -> dict:
    """The WAL's first line, in the ONE schema every tier's writer emits.

    A writer that assembled this mapping itself would be a second copy of a
    closed vocabulary (``record``/``walVersion``/``generation``/``guarantee``)
    with nothing comparing the two copies; deriving both sides from here keeps
    the header byte-identical across the py, wasm and drift writers as the
    schema moves. `generation` starts at 1 and only moves on a generation swap,
    so a fresh WAL never claims generation 0.
    """
    if not isinstance(generation, int) or isinstance(generation, bool) \
            or generation < 1:
        raise ValueError(
            f"a WAL header generation is a positive integer, got {generation!r}"
        )
    return {"record": "header", "walVersion": WAL_VERSION,
            "generation": generation, "guarantee": WAL_GUARANTEE}


# ---------------------------------------------------------------------------
# the step-kind vocabulary and the fork's scope gate (item 250, Slice 2)
# ---------------------------------------------------------------------------
#
# Slice 1 classified a fork's tail from the LIVE timeline, so the vocabulary and
# the scope gate lived on the py backend. Slice 2 reads the same partition back
# out of a durable WAL with no backend on the path, so both are mirrored here —
# the same split item 322 made for the reader, pinned the same way
# (``test_wal_core_agrees_with_py_replay``) so the two copies cannot drift.

KIND_EFFECT = "effect"
KIND_PROVISION = "provision"
KIND_EMISSION = "emission"
KIND_COMPENSATION = "compensation"
KIND_BOUNDARY = "boundary"
KIND_HINGE = "hinge"
KIND_OPAQUE = "opaque"

KINDS = (KIND_EFFECT, KIND_PROVISION, KIND_EMISSION, KIND_COMPENSATION,
         KIND_BOUNDARY, KIND_HINGE, KIND_OPAQUE)

#: The capability tokens an inverse may declare and still be provably
#: HOST-CONFINED, so a fork rewind may run it. Item 250 Decision 2 says why `fs`
#: is the only one. Item 872: this is no longer a second COPY of the rule —
#: ``HOST_CONFINED_CAPS`` and :func:`scope_host_confined` below are handed
#: straight out of the py backend, where the live fork and the recorder that
#: writes the scope both live, so there is exactly one definition and the two
#: cannot drift.
#
# The backend is loaded by FILE through the shared `backends/` resolver (the way
# `revl.test` and `revl.gate` load a tier's emitter), never by requiring a
# backend on `sys.path`, so this reader keeps the property item 322 gave it: it
# reads a WAL with no cordis runtime and no backend importable. The py backend
# is written to be loadable that way (`replay.py` has the same fallback for its
# own sibling), and it imports no cordis at module scope.
#
# The delegation is lazy (module `__getattr__`): a caller that only reads or
# writes WAL lines never pays for loading an emitter-size module.
_PY_REPLAY = None


def _py_replay():
    """The py backend module that owns the single definition of the scope gate."""
    global _PY_REPLAY
    if _PY_REPLAY is None:
        module = sys.modules.get("replay")
        if module is None or not hasattr(module, "scope_host_confined"):
            spec = importlib.util.spec_from_file_location(
                "replay", backends_root() / "python" / "replay.py")
            assert spec is not None and spec.loader is not None
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            # Adopt the name the backend uses for itself, but only when nothing
            # else holds it, so a later `import replay` resolves to this same
            # copy. `replay.py` does the same for its `confidential` sibling.
            sys.modules.setdefault("replay", module)
        _PY_REPLAY = module
    return _PY_REPLAY


def __getattr__(name: str):
    """Expose the backend's scope gate under this module's name (item 872).

    An unknown token already read as CROSSING; an ABSENT scope read as confined,
    so the one input no recorder could vouch for was the one assumed safe. Both
    copies of this fail-open rule are now one definition, which is why these two
    names — the gate and its token set — are the only attributes resolved here.
    """
    if name in ("HOST_CONFINED_CAPS", "scope_host_confined"):
        return getattr(_py_replay(), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


# ---------------------------------------------------------------------------
# the durable model decision (item 250, Slice 3a)
# ---------------------------------------------------------------------------

#: The record kind that makes one model completion durable. Byte-identical to
#: ``replay.RECORD_MODEL_DECISION`` (pinned by the agreement test): the py
#: writer names it and this reader indexes it, and a drift would leave every
#: decision invisible to `revl compare` while the WAL still carried it.
RECORD_MODEL_DECISION = "model-decision"


def settled_descriptor_seqs(records: list) -> set:
    """The `discharge-descriptor` seqs the log itself settles: a `discharge`
    record's ``discharged`` (the commit path) and an `aborted` record's
    ``replayed`` (the runtime's abort path, which `revl recover` replays
    through). The same two records `runtime._settled_seqs` reads, so a reader
    of what is still owed agrees with the replay that settled it."""
    settled: set = set()
    for record in records:
        kind = record.get("record")
        if kind == "discharge":
            settled.update(record.get("discharged") or [])
        elif kind == "aborted":
            settled.update(record.get("replayed") or [])
    return settled


def model_decisions(records: list) -> dict:
    """Index a WAL's ``model-decision`` records by the crossing they describe,
    ``(component, stepIndex) -> record``, in recorded order.

    The key is the completion's own ``effect`` record identity, the one thing
    the writer and a post-mortem reader both hold. A WAL written before Slice
    3a has no such record and indexes to ``{}``; that is indistinguishable from
    a run that made no completion, which the offline surface states rather than
    guesses at (see :data:`revl.branch.NOT_COMPARABLE`)."""
    out: dict = {}
    for record in records:
        if record.get("record") != RECORD_MODEL_DECISION:
            continue
        out[(record.get("component"), record.get("stepIndex"))] = record
    return out


#: The record a run writes to make a value re-run SOUND (issue #2713): the RNG
#: seed and the clock readings the recording ran under. Absent by default, so a
#: WAL written before the record existed is byte-identical and reads as
#: "determinism not captured", which `revl simulate swap` reports as the
#: `seedsAndClock` fact rather than guessing at a diff.
RECORD_DETERMINISM = "determinism"


def determinism(records: list) -> Optional[dict]:
    """The WAL's `determinism` record, or None when it carries none.

    None is an answer, not a failure: no recorder writes the seed or clock
    readings today, so a value diff over that recording would rest on a
    determinism it does not establish. A reader that returned an empty record
    here would make "not captured" indistinguishable from "captured empty"."""
    return next((r for r in records if r.get("record") == RECORD_DETERMINISM),
                None)


#: The approval spend and its emission, as ``replay.WriteAheadLog`` writes them.
RECORD_APPROVAL_CONSUMED = "approval-consumed"
RECORD_APPROVAL_EMISSION = "approval-emission"

#: The two rows that name an approval question's TERMINAL disposition after an
#: operator halt (issue #2991), as ``replay.WriteAheadLog`` writes them:
#: ``ticket-revoked`` for a single-party asking, ``quorum-revoked`` for a
#: multi-party question. Kept apart from ``quorum-expired`` so a reader can tell
#: a question the operator withdrew from one that merely ran out of time: the
#: first is a decision, the second is its absence.
RECORD_TICKET_REVOKED = "ticket-revoked"
RECORD_QUORUM_REVOKED = "quorum-revoked"
RECORD_QUORUM_EXPIRED = "quorum-expired"


def revoked_tickets(records: list) -> list:
    """Every approval question a WAL reports as REVOKED, in recorded order.

    A revoked question was withdrawn by the operator (an ordinary revoke, or the
    E-Stop's sweep of every pending question). Returns
    ``[{hash, component, candidateHash, round, kind, state, by, reason, at,
    estop}]`` with ``state`` always ``"revoked"``. Distinct from
    :func:`expired_tickets` by construction, which is the point: the two are
    different outcomes and folding them would lose which one happened."""
    out = []
    for record in records:
        kind = record.get("record")
        if kind == RECORD_TICKET_REVOKED:
            out.append({
                "hash": record.get("hash"),
                "component": record.get("component"),
                "candidateHash": record.get("candidateHash"),
                "round": record.get("round"), "kind": "single",
                "state": "revoked", "by": record.get("by"),
                "reason": record.get("reason"), "at": record.get("at"),
                "estop": bool(record.get("estop")),
                "withdrewApprovals": list(record.get("withdrewApprovals") or []),
            })
        elif kind == RECORD_QUORUM_REVOKED:
            out.append({
                "hash": record.get("hash"),
                "component": record.get("component"),
                "candidateHash": record.get("candidateHash"),
                "round": record.get("round"), "kind": "quorum",
                "requestId": record.get("requestId"),
                "state": "revoked", "by": record.get("by"),
                "reason": record.get("reason"), "at": record.get("at"),
                "estop": bool(record.get("estop")),
                "withdrewVotes": list(record.get("withdrewVotes") or []),
            })
    return out


def expired_tickets(records: list) -> list:
    """Every approval question a WAL reports as EXPIRED, in recorded order.

    The counterpart of :func:`revoked_tickets`, and deliberately NOT merged with
    it: an expired question ran out of time, a revoked one was withdrawn. Both
    are terminal and neither can be voted on, but only the second is a decision
    the operator made."""
    out = []
    for record in records:
        if record.get("record") != RECORD_QUORUM_EXPIRED:
            continue
        out.append({
            "hash": record.get("hash"),
            "component": record.get("component"),
            "candidateHash": record.get("candidateHash"),
            "round": record.get("round"), "kind": "quorum",
            "requestId": record.get("requestId"),
            "state": "expired", "at": record.get("resolvedAt")
            or record.get("at") or record.get("expiredAt"), "estop": False,
        })
    return out


def approval_spends(records: list) -> list:
    """Every approval spend on a WAL, in recorded order, each joined to its
    emission (issue #1781). Returns ``[{requestId, use, fired}]``.

    A spend and an emission join on ``(requestId, use)``. The session's
    per-call path and the activation gate write ``use``. The runtime path for
    an approval threaded into an emission writes none, and its spends join in
    order on ``requestId`` alone.

    ``fired`` is True only when the matching ``approval-emission`` is on the
    record. False means the spend was made and the crossing never returned:
    not fired, raised mid-crossing, or cut by a crash. A reader must treat it as
    owed or ambiguous. An activation-gate spend is always False here, because
    its crossing is recorded by ``activation-complete``, not by an emission.

    An audit reader only: recovery and the gate read no approval record, so
    nothing here can grant authority."""
    emitted: dict = {}
    for record in records:
        if record.get("record") == RECORD_APPROVAL_EMISSION:
            key = (record.get("requestId"), record.get("use"))
            emitted[key] = emitted.get(key, 0) + 1
    out = []
    for record in records:
        if record.get("record") != RECORD_APPROVAL_CONSUMED:
            continue
        key = (record.get("requestId"), record.get("use"))
        fired = emitted.get(key, 0) > 0
        if fired:
            emitted[key] -= 1
        out.append({"requestId": key[0], "use": key[1], "fired": fired})
    return out


def seqs_of(records: list, kinds) -> set:
    """The integer seqs named by records of the given kinds.

    A record with no integer ``seq`` (missing, non-int, or a bool) names
    nothing: it must not put ``None`` in the set, or a seq-less ``effect``
    would read as settled."""
    return {r.get("seq") for r in records
            if r.get("record") in kinds and type(r.get("seq")) is int}


def settled_seqs(records: list) -> set:
    """The seqs an ``emission-complete`` or ``operator-resolved`` record settles."""
    return seqs_of(records, ("emission-complete", "operator-resolved"))


def unresolved_crossings(records: list) -> list:
    """Conservative settlement check; a report alone never settles a crossing."""
    settled = settled_seqs(records)
    flushed = seqs_of(records, ("flushed",))
    last_approved = max((i for i, r in enumerate(records)
                         if r.get("record") == "commit-approved"), default=-1)
    outstanding = []
    for index, record in enumerate(records):
        kind, seq = record.get("record"), record.get("seq")
        if kind == "effect" and record.get("kind") == "emission" and seq not in settled:
            outstanding.append({"kind": "emission", "seq": seq})
        elif kind == "deferred-emission" and index < last_approved and seq not in flushed | settled:
            outstanding.append({"kind": "deferred-emission", "seq": seq})
    emitted = {}
    for record in records:
        if record.get("record") == "approval-emission":
            key = (record.get("requestId"), record.get("use"))
            emitted[key] = emitted.get(key, 0) + 1
    for index, record in enumerate(records):
        if record.get("record") != "approval-consumed":
            continue
        key = (record.get("requestId"), record.get("use"))
        if emitted.get(key, 0):
            emitted[key] -= 1
            continue
        if record.get("seq") in settled:
            continue
        if record.get("scope") == "activation":
            for following in records[index + 1:]:
                if following.get("record") in ("header", "generation"):
                    break
                if following.get("record") == "activation-complete":
                    break
            else:
                following = {}
            if following.get("record") == "activation-complete":
                continue
        outstanding.append({"kind": "approval-consumed", "seq": record.get("seq"),
                            "requestId": key[0], "use": key[1]})
    return outstanding


def resolve_crossing(path: str, seq: int) -> None:
    """Record an operator's acknowledgement of one unresolved sequence."""
    loaded = read_wal(path)
    records = loaded["records"]
    if not any(item.get("seq") == seq for item in unresolved_crossings(records)):
        raise ValueError(f"seq {seq} is not an unresolved crossing")
    # Use the existing crash-tail sealer before appending an acknowledgement.
    if loaded["torn"]:
        seal_torn_tail(path, require_sync=True)
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(json.dumps({"record": "operator-resolved", "seq": seq}) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


#: The records that commit ONE opening of a WAL: its activation finished
#: (``activation-complete``), or its activation gate approved the commit
#: (``commit-approved``, the approved-to-discharged window). Either one makes
#: that opening's effects committed work recovery must NOT invert.
COMMITTING_RECORDS = ("activation-complete", "commit-approved")


#: The records that START a later opening of a reused WAL: the py writer's
#: ``generation`` record, and a repeated ``header`` from a compiled tier (the
#: first header is never in the record list, see :func:`read_wal`).
OPENING_BOUNDARIES = ("generation", "header")


def opening_intervals(records: list) -> list:
    """The records each OPENING of a WAL file owns, in order (issue #3147).

    A WAL opened more than once -- a later run appending to the same ``--wal``
    path, or a ``--watch`` reload -- starts a later opening with a
    ``generation`` record when that opening carries an IR (#641/#642). A
    compiled tier (go, java, rust) that appends to an existing ``REVL_WAL``
    stamps a second ``header`` instead, which :func:`read_wal` keeps in the
    record list for exactly this split. Everything from either boundary until
    the next one belongs to that opening; the records before the first belong
    to the first opening, whose generation the header carried. A
    single-opening WAL yields one interval, so every single-run caller reads
    exactly as before.
    """
    intervals: list = [[]]
    for record in records:
        if record.get("record") in OPENING_BOUNDARIES:
            intervals.append([])
        intervals[-1].append(record)
    return intervals


def interval_committed(interval: list) -> bool:
    """Whether ONE opening's interval holds its own commit proof.

    ``activation-complete`` means that opening's activation finished;
    ``commit-approved`` means its activation gate approved the commit (item 245
    Decision 3's window). A LATER opening's interval is separate state, so its
    crash can no longer borrow this proof (issue #3147).
    """
    return any(r.get("record") in COMMITTING_RECORDS for r in interval)


def read_wal(path: str) -> dict:
    """Load a WAL from disk into ``{header, records, complete, torn}``.

    Tier-agnostic: it parses JSON Lines and classifies by the ``record`` field,
    so it reads a WAL written by the py in-process driver or by a non-py tier's
    subprocess identically. ``complete`` is whether the LATEST opening's
    ``activation-complete`` marker is present: a file appended to by a later run
    (``--wal PATH`` reuses it, #641/#642) still carries the PRIOR opening's
    marker, and that marker proves only that the prior opening finished, never
    the opening that crashed (issue #3147). A trailing half-written line (a
    genuine ``kill -9`` can leave one) is tolerated and reported as ``torn``
    rather than crashing the recovery that exists to handle exactly that.

    Two integrity gates run ahead of the roll-forward/roll-back decision (item
    413), both fail-closed via :class:`WALIntegrityError`:

    * a header whose ``walVersion`` is not in :data:`SUPPORTED_WAL_VERSIONS` is
      REFUSED, not read as if current;
    * an unparseable line is tolerated ONLY when it is the last line in the file
      (the crash-interrupted write). An unparseable line with any content after
      it is MID-FILE corruption and is refused, because silently skipping it
      would drop a committed record and corrupt cleanup replay.

    "Unparseable" covers a line that is not valid UTF-8, not only one that is not
    valid JSON: a ``kill -9`` mid-write can tear a record in the middle of a
    multibyte character, so the file is read as BYTES and each line is decoded
    individually. A torn trailing multibyte record is classified ``torn`` exactly
    as a torn trailing JSON record is, rather than tracebacking with a
    ``UnicodeDecodeError`` the recovery exists to absorb; a non-UTF-8 line with
    content after it is the same mid-file corruption a non-JSON one is, and is
    refused the same way.

    A missing header is left as ``{}`` (an empty or pre-header WAL is a valid
    nothing-to-recover input); the version gate only fires when a header exists.
    The gate reads no approval or grant record, so authority injection stays
    impossible. On a supported version with a clean or trailing-torn file the
    output is byte-identical to the pre-413 reader, so
    ``test_wal_core_agrees_with_py_replay`` still pins this to
    ``replay.WriteAheadLog.read``.
    """
    header: dict = {}
    records: list = []
    complete = False
    torn = False
    # One streaming pass (issue #4385): the torn-vs-corrupt verdict on an
    # unparseable line depends on whether content follows it, which is only
    # known at EOF; so the verdict is deferred there instead of paid for
    # with a first pass over the whole file. `bad_index` holds the first
    # unparseable content line and `last_content` the last content line
    # seen, so the corruption message keeps its exact line count. The file
    # is read as BYTES so a trailing record torn mid-multibyte-character
    # decodes as `torn` rather than raising.
    bad_index = -1
    last_content = -1
    with open(path, "rb") as handle:
        for index, raw_byte_line in enumerate(handle):
            if not raw_byte_line.strip():
                continue
            last_content = index
            if bad_index >= 0:
                # content after an unparseable line: the verdict is
                # corruption, raised at EOF with the full count; there is no
                # need to parse the lines after it.
                continue
            try:
                line = raw_byte_line.decode("utf-8").strip()
                entry = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                bad_index = index
                continue
            kind = entry.get("record")
            if kind == "placement-index":
                names = ", ".join(p.get("wal", "?")
                                  for p in entry.get("processes") or [])
                raise PlacementIndexNotAWAL(
                    f"{path} is the index of a placement run, not a WAL: each "
                    f"process wrote its own ({names}). `revl recover --wal "
                    f"{path}` recovers all of them; read one process's WAL by "
                    f"its own path.")
            if kind == "header":
                if header:
                    # issue #3147: the go, java and rust sinks append to an
                    # existing REVL_WAL and stamp a fresh `header` instead of a
                    # `generation` record. A REPEATED header is therefore a
                    # later opening's boundary: keep it in the record list for
                    # `opening_intervals` and reset `complete` exactly as a
                    # `generation` record does. Since issue #4421 those sinks
                    # RESUME the seq counter from the existing log instead of
                    # restarting at 0, so the repeated header delimits openings
                    # without splitting the seq space.
                    complete = False
                    records.append(entry)
                header = entry
                _check_version(header, path)
            elif kind == "activation-complete":
                complete = True
                records.append(entry)
            elif kind == "generation":
                # issue #3147: a later opening writes this record and then owns
                # its own terminal marker. Reset, so a reused file's
                # `activation-complete` (which belongs to an EARLIER opening) is
                # not read as the latest opening's; a crash mid-activation must
                # not borrow the prior run's completion.
                complete = False
                records.append(entry)
            else:
                records.append(entry)
    if bad_index >= 0:
        if bad_index == last_content:
            torn = True   # a partial FINAL record: the crash itself
        else:
            raise WALIntegrityError(
                f"WAL {path} is corrupt at line {bad_index + 1}: an unparseable "
                f"record with {last_content - bad_index} line(s) after it. This is "
                "mid-file corruption, not a crash-torn trailing line; refusing "
                "to read past it would silently drop committed records."
            ) from None
    return {"header": header, "records": records,
            "complete": complete, "torn": torn}


def _last_newline_offset(handle, size: int) -> int:
    """Offset of the last ``b"\\n"`` in an open binary file of ``size`` bytes, or
    ``-1`` when the file holds no newline at all. Scans backward in chunks so a
    large WAL is not read whole into memory just to find its final boundary."""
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


def seal_torn_tail(path: str, *, require_sync: bool = False) -> None:
    """Truncate a never-acknowledged partial trailing write so the WAL ends at a
    clean record boundary before it is appended to (issue #535).

    Every WAL record is written as one fsync'd ``json.dumps(record) + "\\n"``, so
    a durable WAL always ends in a newline. A file that does NOT end in a newline
    therefore carries a torn trailing line — an interrupted final write (a real
    ``kill -9`` can leave one) that was never acknowledged. Left in place, the
    next appended record MERGES onto it: the two become one line that no longer
    parses, silently swallowing the freshly appended record (a dropped
    ``replay-fence`` re-runs an undeclared inverse on every recovery — R-C1); and
    once any record follows, that unparseable line is MID-FILE corruption, which
    the item 413 gate refuses forever (R-C2).

    Sealing removes exactly that torn tail: it truncates the file back to the
    byte after its last newline (or to empty when the file has no newline at
    all), fsync'ing the result. ONLY a non-newline-terminated tail is ever
    removed, so a completed, acknowledged record — always newline-terminated — is
    never touched. This is the physical, durable form of the skip
    :func:`read_wal` already performs for a torn LAST line, applied by every
    appender so a reopened WAL stays clean instead of merging its torn tail into
    permanent corruption.
    """
    try:
        size = os.path.getsize(path)
    except OSError:
        return  # no log yet: nothing to seal
    if size == 0:
        return
    with open(path, "rb") as handle:
        handle.seek(size - 1)
        if handle.read(1) == b"\n":
            return  # already ends at a clean record boundary
        cut = _last_newline_offset(handle, size)
    new_len = cut + 1  # keep through the last newline; 0 when the file has none
    if new_len == size:
        return
    with open(path, "r+b") as handle:
        handle.truncate(new_len)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except (OSError, ValueError):  # pragma: no cover — e.g. a pipe target
            if require_sync:
                raise


def _check_version(header: dict, path: str) -> None:
    """Refuse a WAL whose header names a version this reader cannot read.

    Only called when a header record is present, so an empty or pre-header WAL
    stays a valid nothing-to-recover input.
    """
    version = header.get("walVersion")
    if version not in SUPPORTED_WAL_VERSIONS:
        raise WALIntegrityError(
            f"WAL {path} declares walVersion {version!r}, which this reader does "
            f"not support (supported: {sorted(SUPPORTED_WAL_VERSIONS)}). Refusing "
            "to read an incompatible WAL as if it were the current format."
        )


class NonDurableWALWarning(UserWarning):
    """The approval WAL is being written somewhere the OS may clear (item 413,
    issue #289).

    Raised as a warning, not an error, and the reasoning is deliberate. Refusing
    to start was considered and rejected:

    * the WAL is the gate's *record*, not its *enforcement*. The gate still
      refuses everything it would refuse with a durable WAL; what is lost is the
      ability to replay or audit a decision after a crash. Turning a degraded
      record into a dead session takes a host that works (read-only HOME,
      immutable container image, locked-down CI runner) and stops it working;
    * the load path is already fail-closed where it matters — ``session.load``
      refuses a policy load with no recording at all. A WAL that exists but sits
      on volatile storage is strictly more recoverable than no WAL;
    * a refusal is trivially worked around by setting ``REVL_WAL_DIR`` to a
      tempdir, which reintroduces the silent non-durability this warning exists
      to end, except now it is invisible again *and* looks deliberate.

    So the fallback stays, and the loss of the property becomes loud instead:
    named durable candidates, the reason each failed, where the WAL actually
    landed, and what it costs. `revl doctor` reports the same fact as a WARN.
    """


@dataclass(frozen=True)
class WALDirResolution:
    """Where the approval WAL directory resolved to, and whether it is durable.

    ``attempts`` is the ordered ``(candidate, reason)`` list of durable locations
    that could NOT be created — empty when the first candidate worked. It is the
    evidence half of the warning: an operator needs the *why* (a read-only HOME
    reads very differently from a HOME that does not exist) far more than the
    bare fact that the fallback happened.
    """

    directory: str
    durable: bool
    attempts: tuple[tuple[str, str], ...] = ()

    def summary(self) -> str:
        """One line, for a table row (`revl doctor`)."""
        if self.durable:
            return f"durable approval-WAL directory {self.directory}"
        tried = "; ".join(f"{path} ({reason})" for path, reason in self.attempts)
        return ("NOT durable — the approval WAL falls back to the process "
                f"tempdir {self.directory}, which the OS may clear at any time. "
                f"Durable locations tried: {tried or 'none'}. "
                "Set $REVL_WAL_DIR to a writable durable directory.")

    def describe(self) -> str:
        """The full operator-facing explanation used for the warning text."""
        if self.durable:
            return self.summary()
        lines = [
            "the revl approval WAL is NOT DURABLE: no per-user state directory "
            "could be created, so it falls back to the process temporary "
            f"directory {self.directory}, which the operating system may clear "
            "at any time (a reboot, a tmp reaper).",
            "",
            "The WAL is the record of what the approval gate authorised. On "
            "volatile storage that record can vanish before it is read, so "
            "`revl recover` may find nothing to replay after a crash and an "
            "audit of what was approved has no source. The gate still refuses "
            "everything it would otherwise refuse — what is lost is the "
            "durability of the record, silently, until now.",
            "",
            "Durable locations tried, and why each failed:",
        ]
        if self.attempts:
            lines += [f"  - {path}: {reason}" for path, reason in self.attempts]
        else:
            lines.append("  - (none: no durable candidate was even attempted)")
        lines += [
            "",
            "To restore durability, point $REVL_WAL_DIR (or $XDG_STATE_HOME) at "
            "a writable directory on durable storage. `revl doctor` reports this "
            "same check.",
        ]
        return "\n".join(lines)


def wal_dir_candidates() -> list[str]:
    """The ordered durable candidates :func:`resolve_wal_dir` will try.

    Split out so `revl doctor` and the warning can NAME what was tried without
    re-deriving the precedence, and so the precedence itself has one definition.
    """
    override = os.environ.get("REVL_WAL_DIR")
    if override:
        return [override]
    candidates = []
    xdg_state = os.environ.get("XDG_STATE_HOME")
    if xdg_state:
        candidates.append(os.path.join(xdg_state, "revl", "approval-wal"))
    elif sys.platform == "darwin":
        candidates.append(os.path.expanduser(
            "~/Library/Application Support/revl/approval-wal"))
    # Always keep the XDG state default as a final durable candidate so a
    # macOS host with an unwritable Application Support still lands durable.
    candidates.append(os.path.expanduser("~/.local/state/revl/approval-wal"))
    return candidates


def _probe_wal_dir_writable(directory: str) -> None:
    """Raise :class:`OSError` unless a WAL file can be created in ``directory``.

    ``os.access`` is checked first for a cheap, named reason, then a uniquely
    named probe file is created and removed, because ``os.access`` answers from
    the mode bits and misses denials such as a read-only mount or a file sandbox.
    """
    if not os.access(directory, os.W_OK | os.X_OK):
        raise PermissionError(
            errno.EACCES, "directory is not writable", directory)
    probe = os.path.join(directory, f".revl-probe-{os.getpid()}-{uuid.uuid4().hex}")
    fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.close(fd)
    finally:
        # A failed cleanup alone does not make a writable directory unusable.
        with contextlib.suppress(OSError):
            os.unlink(probe)


def resolve_wal_dir() -> WALDirResolution:
    """Resolve the approval-WAL directory, reporting HOW it resolved.

    The durability logic is :func:`default_wal_dir`'s, unchanged; this is the
    same walk with the outcome kept instead of discarded, so a caller that wants
    to *report* on the setup (`revl doctor`) can do so without triggering the
    warning, and :func:`default_wal_dir` can warn off the same evidence.

    It creates the directory it returns — resolving is the probe. That is the
    only honest answer to "where will the WAL go": a candidate is durable
    exactly when it can be created ``0o700`` and a file can be written in it.
    ``makedirs(exist_ok=True)`` succeeds on an existing directory without
    checking anything, so a candidate that exists but is not writable (mode bits,
    a read-only mount, a restrictive file sandbox) is also recorded in
    ``attempts`` and the walk moves on to the next candidate.
    """
    attempts: list[tuple[str, str]] = []
    for directory in wal_dir_candidates():
        try:
            os.makedirs(directory, mode=0o700, exist_ok=True)
            _probe_wal_dir_writable(directory)
        except OSError as exc:
            attempts.append((directory, f"{type(exc).__name__}: {exc}"))
            continue
        return WALDirResolution(directory, True, tuple(attempts))
    return WALDirResolution(tempfile.gettempdir(), False, tuple(attempts))


def default_wal_dir() -> str:
    """The durable, per-user directory the approval WAL defaults into (item 413).

    "The gate's authority is the WAL", yet the default lived under
    :func:`tempfile.gettempdir`: reboot-wiped (a crash-plus-reboot lost the very
    recovery record recovery exists to read) and world-traversable on a shared
    host. This returns a per-user STATE directory that survives a reboot and is
    created owner-only (mode ``0o700``), so another local account can neither
    read nor splice the gate's authority:

    * ``$REVL_WAL_DIR`` when the embedder set it (an explicit host override);
    * else ``$XDG_STATE_HOME/revl/approval-wal`` when ``XDG_STATE_HOME`` is set;
    * else ``~/Library/Application Support/revl/approval-wal`` on macOS;
    * else ``~/.local/state/revl/approval-wal`` (the XDG state default).

    It always returns a directory that exists. If none of the durable candidates
    can be created (a read-only or absent HOME), it falls back to the process
    tempdir: a reboot-wiped WAL is worse than a durable one, but a gate that
    cannot open a WAL at all is worse than either, and the fail-closed load path
    (``session.load`` refuses a policy load with no recording) still holds.

    That fallback used to be SILENT, which is the whole of issue #289: the WAL
    quietly stopped providing the one property it exists for and nothing said
    so. It now raises :class:`NonDurableWALWarning` naming every durable
    candidate tried, why each failed, where the WAL actually landed, and what
    that costs. Nothing is emitted on the normal (durable) path — see
    :class:`NonDurableWALWarning` for why this warns rather than refuses.
    """
    resolution = resolve_wal_dir()
    if not resolution.durable:
        warnings.warn(resolution.describe(), NonDurableWALWarning, stacklevel=2)
    return resolution.directory


def default_wal_path(session_id: str) -> str:
    """The default durable WAL file for one session under :func:`default_wal_dir`.

    The filename keeps the ``revl-approval-<session>.wal`` spelling the tempdir
    default used, so nothing downstream that globs approval WALs needs to change;
    only the directory moves from the reboot-wiped, world-traversable tempdir to
    the owner-only per-user state directory (item 413).
    """
    return os.path.join(default_wal_dir(), f"revl-approval-{session_id}.wal")

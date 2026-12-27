"""`revl replay branch WAL --mode exact`: re-run a recorded branch with every
model crossing answered from its recorded `model-decision` record (item 250,
Slice 3b, the live half; docs/design/250-slice3b-replay-modes.md).

Exact replay rests on the RECORDED RESPONSE, never on re-sampling: temperature
and seed do not make a model repeatable. The only recorded response a WAL can
carry is the completion an item 517 evidence object RETAINED, and only a
VERIFIED one is served. A retention over an input whose origins carry `secret`
or `confidential` is refused at seal time (`model_evidence._check_retained`),
so such a crossing has no answer here and exact replay refuses it by name
instead of writing or reading confidential bytes.

A crossing with no servable answer stops the replay with
:class:`ReplayAnswerMissing`. It never falls through to a live model call.

The parent WAL is read and never written: the replay records onto its own
branch WAL, whose first record is a `fork-branch` lineage record naming the
parent, the same seam item 250 Slice 1/2 uses, so the parent stays frozen.
"""

from __future__ import annotations

import json
from typing import Any, Optional

from .model_evidence import from_wal_record, reconstruct
from .wal import WALIntegrityError, read_wal

RECORD_MODEL_DECISION = "model-decision"

#: The refusal links, so a caller branches on WHICH gap stopped the replay.
MISSING_RECORD = "no-decision-recorded"
MISSING_EVIDENCE = "not-sealed"
MISSING_KEY = "no-key"
MISSING_VERIFIED = "not-verified"
MISSING_COMPLETION = "no-retained-completion"


class ReplayBranchError(RuntimeError):
    """A replay could not be started from this WAL."""


class ReplayAnswerMissing(ReplayBranchError):
    """A model crossing under exact replay has no recorded answer to serve.

    Raised out of the crossing, so the replay stops there and the host model is
    never called in its place."""

    def __init__(self, crossing: tuple, link: str, reason: str):
        self.crossing = tuple(crossing)
        self.link = link
        self.reason = reason
        super().__init__(
            f"exact replay refused at crossing {list(self.crossing)} "
            f"({link}): {reason}. No model is called in its place")


def _decode(completion: str) -> Any:
    """The retained completion as the host returned it: JSON when it parses
    (a structured return), the text otherwise."""
    try:
        return json.loads(completion)
    except ValueError:
        return completion


class AnswerBook:
    """The recorded answers of one WAL, keyed by `(component, stepIndex)`.

    Callable as the runtime's replay answer source
    (`runtime.revl_engage_replay_answers`): `book(crossing)` returns the
    recorded raw host return or raises :class:`ReplayAnswerMissing`."""

    def __init__(self, path: str, evidence_key: Optional[bytes]):
        try:
            wal = read_wal(path)
        except OSError as error:
            raise ReplayBranchError(f"cannot read WAL {path}: {error}") from None
        except WALIntegrityError as error:
            raise ReplayBranchError(str(error)) from None
        self.path = path
        self.records = wal["records"]
        self._key = evidence_key
        self._entries = {}
        for record in self.records:
            if record.get("record") == RECORD_MODEL_DECISION:
                crossing = (record.get("component"), record.get("stepIndex"))
                self._entries[crossing] = record
        self.served: list = []

    def crossings(self) -> list:
        return [list(c) for c in self._entries]

    def answer(self, crossing: tuple) -> Any:
        crossing = tuple(crossing)
        record = self._entries.get(crossing)
        if record is None:
            raise ReplayAnswerMissing(
                crossing, MISSING_RECORD,
                "the WAL carries no `model-decision` record for this crossing")
        evidence = from_wal_record(record)
        if evidence is None:
            raise ReplayAnswerMissing(
                crossing, MISSING_EVIDENCE,
                "the decision carries no sealed evidence, so no answer was "
                "retained")
        if self._key is None:
            raise ReplayAnswerMissing(
                crossing, MISSING_KEY,
                "no evidence key was supplied, so the seal is unchecked and "
                "nothing is read out of it")
        reading = reconstruct(evidence, self._key, at=crossing)
        if not reading["verified"]:
            raise ReplayAnswerMissing(
                crossing, MISSING_VERIFIED,
                f"the evidence did not verify ({reading['link']}: "
                f"{reading['reason']})")
        retained = evidence.get("retained")
        completion = retained.get("completion") \
            if isinstance(retained, dict) else None
        if not isinstance(completion, str):
            raise ReplayAnswerMissing(
                crossing, MISSING_COMPLETION,
                "the verified decision retained no completion (none was kept, "
                "or its input's origins forbid keeping one)")
        self.served.append(list(crossing))
        return _decode(completion)

    __call__ = answer


def replay_exact(path: str, body, *, runtime, replay, branch_wal: str,
                 evidence_key: Optional[bytes], component: str) -> dict:
    """Re-run one recorded branch in `exact` mode.

    ``body(timeline)`` is the branch: the same code the recorded run executed,
    recording onto ``timeline``. Every model crossing it makes is answered from
    the parent WAL's record (:class:`AnswerBook`); a crossing with no servable
    answer raises :class:`ReplayAnswerMissing` out of the crossing and the
    branch stops there. ``runtime`` and ``replay`` are the backend modules the
    run was recorded with.

    The parent WAL is only read. The re-run records onto ``branch_wal``, whose
    first record is a `fork-branch` lineage record naming the parent, so the
    parent session stays frozen and is never appended to."""
    import os  # noqa: PLC0415 - stdlib
    if os.path.abspath(branch_wal) == os.path.abspath(path):
        raise ReplayBranchError(
            "the branch WAL is the parent WAL; exact replay never writes the "
            "parent, so name a separate branch WAL")
    if os.path.exists(branch_wal) and os.path.getsize(branch_wal) > 0:
        raise ReplayBranchError(
            f"branch WAL {branch_wal} already holds records; exact replay "
            "starts a fresh branch")
    book = AnswerBook(path, evidence_key)
    wal = replay.WriteAheadLog(branch_wal, ir={}, generation=1).open()
    wal.record_fork_branch(
        branch=os.path.splitext(os.path.basename(branch_wal))[0],
        parent=os.path.splitext(os.path.basename(path))[0], at=0,
        parent_wal=os.path.abspath(path),
        preserved={"modelAnswers": "recorded"},
        not_preserved=["liveModel"])
    timeline = replay.Timeline(component)
    timeline.attach_wal(wal, {})
    runtime.revl_engage_replay_answers(book)
    try:
        result = body(timeline)
    finally:
        runtime.revl_engage_replay_answers(None)
        if wal.is_open:
            wal.close()
    return {"kind": "revl.replay-branch", "mode": "exact",
            "parentWal": os.path.abspath(path),
            "branchWal": os.path.abspath(branch_wal),
            "served": list(book.served), "result": result,
            "timeline": timeline}

"""One participant process of a coordinated deploy (item 118, Slice 1).

Spawned by the conductor (`src/revl/deploy.py`'s :class:`ProcessParticipant`)
and driven over newline-delimited JSON on stdin/stdout — the same control
channel shape `_process_runner.py` already uses for `repoint`.

The reason this is a separate process and not a callable is the design's first
CRITICAL: **the LIFO rollback theorem `apply` proves does not cross a seam.**
Everything that would let someone else undo this participant's work lives HERE
and nowhere else:

  * the ordered accumulator of applied effects and their inverses, in this
    process's memory;
  * the durable WAL, written by this process as each effect commits;
  * the boundary state itself (a JSON `world` file this process owns).

The boundary state is held in memory across a run and published with ONE
atomic durable write at the end of commit/abort instead of a read-parse-write
round trip per effect (issue #4402, PERF-53). That relies on two things this
protocol already guarantees: the world file is THIS process's own (each
participant's spec names its own `{identity}.world.json`), and the conductor
drives participants sequentially, so a participant's first read happens after
every earlier participant's publish completed. The WAL record stream is
unchanged: effect records still append as each effect applies, and the
world publish still precedes the `activation-complete` record, so a crash
between them leaves a WAL recovery unwinds rather than a completion record
over state that was never written.

The conductor holds a pipe and a name. When it sends ``{"op": "abort"}`` it is
making a REQUEST; the unwind below runs here, newest-first, and this process
reports what it settled to. A conductor that cannot reach us gets nothing back
and must report `unresolved` — it cannot substitute its own unwind for ours,
which is exactly why the cross-process protocol is coordinated rather than a
lift of `apply.py`'s in-process theorem.

Commands (one JSON object per line, one reply per command):

    {"op": "prepare"}  -> {"ok": bool, ...}    no effects; fully reversible by
                                               doing nothing
    {"op": "commit"}   -> {"ok": bool, ...}    apply this slice's effects in
                                               order, appending the WAL. On a
                                               local failure this process
                                               ALREADY unwound its own slice
                                               LIFO and proved its own
                                               no-residue before answering.
    {"op": "abort"}    -> {"ok": bool, ...}    run our OWN local LIFO unwind
                                               back to the prior generation
    {"op": "status"}   -> the applied set + residue as this process sees it

Spec (argv[1], a JSON file):

    {"identity": "db", "world": "<path>", "wal": "<path>",
     "generation": 2,           # optional: the federation generation (default 0)
     "effects": [{"name": "row", "reversible": true}, ...],
     "failAt": 1,               # optional: fail the commit at this index
     "refusePrepare": "why",    # optional: refuse in PREPARE instead
     "dieAtAbort": true}        # optional: exit(1) on abort, so the conductor
                                # sees an unreachable participant
"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
from pathlib import Path

WAL_VERSION = 1


class WorldDurabilityError(OSError):
    """The boundary-state world file was atomically swapped into place but its
    durable publication could not be CONFIRMED — a temp-file ``fsync``, the
    ``os.replace``, or the containing-directory ``fsync`` failed. Raised instead
    of returning so a caller never reads a normal return as durable success
    (issue #627). It is an ``OSError`` because the underlying fault always is."""


def _fsync_parent_dir(path: Path) -> bool:
    """Durably publish a just-completed ``os.replace`` by ``fsync``-ing the
    directory that holds ``path``.

    ``os.replace`` swaps the file content atomically, but the rename is itself a
    change to the *containing directory* — until that directory is fsynced a
    machine crash can lose the new directory entry and leave the OLD file, so a
    successful ``os.replace`` alone is process-crash atomic, not durable across a
    power loss. On POSIX this fsyncs the directory and returns ``True`` (durable
    publication confirmed); a real sync failure there is raised as
    :class:`WorldDurabilityError`, never swallowed. On a platform without
    directory-fsync semantics (notably non-POSIX) it makes no false claim: it
    returns ``False`` — PUBLISHED but durability-unknown — rather than implying a
    guarantee the platform cannot give (issue #627)."""
    if os.name != "posix":
        return False
    try:
        dir_fd = os.open(str(path.parent), os.O_RDONLY)
    except OSError as exc:
        raise WorldDurabilityError(
            f"could not open the directory publishing {path.name} to fsync it: "
            f"{exc}") from exc
    try:
        os.fsync(dir_fd)
    except (OSError, ValueError) as exc:
        raise WorldDurabilityError(
            f"could not fsync the directory publishing {path.name}: {exc}") from exc
    finally:
        os.close(dir_fd)
    return True


def _seal_torn_tail(path: str) -> None:
    """Truncate a never-acknowledged partial trailing write so this participant's
    WAL ends at a clean record boundary before it is appended to (issue #535).

    A durable WAL always ends in a newline; a file that does not is carrying a
    torn final write from a crash. Reopening in append mode without sealing merges
    that torn tail with the next record and corrupts the file mid-flight. This
    removes exactly the non-newline-terminated tail and fsyncs; a completed,
    newline-terminated record is never touched. Behaviourally identical to
    ``revl.wal.seal_torn_tail`` (kept inline: this module runs standalone in the
    participant subprocess)."""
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
        chunk = 4096
        pos = size
        cut = -1
        while pos > 0:
            step = min(chunk, pos)
            pos -= step
            handle.seek(pos)
            buf = handle.read(step)
            idx = buf.rfind(b"\n")
            if idx != -1:
                cut = pos + idx
                break
    new_len = cut + 1
    if new_len == size:
        return
    with open(path, "r+b") as handle:
        handle.truncate(new_len)
        handle.flush()
        try:
            os.fsync(handle.fileno())
        except (OSError, ValueError):  # pragma: no cover — e.g. a pipe target
            pass


class _Participant:
    """This process's slice: its accumulator, its WAL, its boundary state."""

    def __init__(self, spec: dict) -> None:
        self.identity = spec.get("identity") or "?"
        self.generation = int(spec.get("generation", 0))
        self.world_path = spec["world"]
        self.wal_path = spec["wal"]
        self.effects = list(spec.get("effects") or [])
        self.fail_at = spec.get("failAt")
        self.refuse_prepare = spec.get("refusePrepare")
        self.die_at_abort = bool(spec.get("dieAtAbort"))
        # The ordered accumulator: (effect, inverse-or-None). Held HERE, in this
        # process's memory, which is the whole point.
        self.applied: list[tuple[dict, dict | None]] = []
        self._wal_open = False
        # The boundary state, held in memory across the run (issue #4402). None
        # until the first access loads it from the file.
        self._world_cache: dict | None = None

    # -- boundary state -----------------------------------------------------

    def _read_world(self) -> dict:
        """The boundary state as the FILE currently holds it.

        Used for the first load, for `status`, and for the unwind's no-residue
        proof, which must re-read the published file rather than trust the
        in-memory copy.
        """
        try:
            return json.loads(Path(self.world_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}

    def _world(self) -> dict:
        """The in-memory boundary state, loaded once per run (issue #4402).

        Mutations happen here and are published once by `_publish_world` at the
        end of commit/abort, instead of a read-parse-write round trip per
        effect. The file is this process's own and the conductor drives
        participants sequentially, so the first load already sees every earlier
        participant's publish.
        """
        if self._world_cache is None:
            self._world_cache = self._read_world()
        return self._world_cache

    def _publish_world(self) -> None:
        """Atomically and durably publish the in-memory world, once per phase.

        The return of `_write_world` (confirmed-durable vs published-but-
        unknown off POSIX) is ignored exactly as the per-effect writes ignored
        it before; a sync fault still raises `WorldDurabilityError` out of the
        phase, leaving the previous generation's file whole.
        """
        self._write_world(self._world())

    def _write_world(self, world: dict) -> bool:
        """Atomically replace the boundary-state world file AND durably publish
        it (R-C9, issue #538; durability contract, issue #627).

        A plain truncate-then-write (``write_text``) leaves a half-written — or
        empty — world file if this process is killed mid-write, and the recovery
        path (this process on restart, or ``recovery.py`` reading the mount)
        then reads that torn file as lost boundary state. Write the payload to a
        sibling temp file, fsync it, ``os.replace`` it over the target, then
        fsync the containing directory: the rename is atomic on POSIX, so a
        reader always sees either the whole old file or the whole new one, never
        a torn one, and the directory fsync makes the new entry survive a power
        loss rather than only a process crash.

        **Durability contract.** This promises DURABLE PUBLICATION, not merely
        process-crash atomicity. On a normal return of ``True`` the new content
        has been atomically swapped in and its publication confirmed durable
        (temp file fsynced, then the containing directory fsynced). Returning
        ``False`` means the content is atomically PUBLISHED but its durability is
        UNKNOWN because the platform has no directory-fsync semantics (non-POSIX)
        — reported honestly so a caller never mistakes it for confirmed durable.
        A sync/replace fault is never swallowed: it raises
        :class:`WorldDurabilityError` (issue #627 — the prior code caught the
        temp-file ``fsync`` failure and continued, returning as if durable, and
        never fsynced the parent directory), leaving the previous generation's
        file whole and no temp residue behind."""
        path = Path(self.world_path)
        payload = json.dumps(world, sort_keys=True, indent=1) + "\n"
        fd, tmp = tempfile.mkstemp(dir=str(path.parent),
                                   prefix=path.name + ".", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
                handle.flush()
                # A swallowed fsync here would let us return as if the bytes were
                # durable when the kernel may never persist them (issue #627):
                # surface it, do not continue.
                try:
                    os.fsync(handle.fileno())
                except (OSError, ValueError) as exc:
                    raise WorldDurabilityError(
                        f"could not fsync the new {path.name} temp file: "
                        f"{exc}") from exc
            os.replace(tmp, path)
        except BaseException:
            # never leave the sibling temp file behind on any failure
            try:
                os.unlink(tmp)
            except OSError:  # pragma: no cover — already gone
                pass
            raise
        # The atomic swap is done and the temp file is gone; durably PUBLISH the
        # rename. A failure here surfaces (WorldDurabilityError) — the content is
        # in place but its durability is not confirmed, so we must not report
        # success — while a non-POSIX platform returns False (published,
        # durability-unknown) rather than implying a guarantee it cannot make.
        return _fsync_parent_dir(path)

    def _referent(self, effect: dict) -> str:
        return f"{self.identity}:{effect['name']}"

    # -- the WAL ------------------------------------------------------------

    def _append(self, record: dict) -> None:
        if not self._wal_open:
            self._raw({"record": "header", "walVersion": WAL_VERSION,
                       "generation": self.generation,
                       "participant": self.identity})
            self._wal_open = True
        self._raw(record)

    def _raw(self, record: dict) -> None:
        _seal_torn_tail(self.wal_path)  # never merge a torn tail with a record (#535)
        with open(self.wal_path, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True) + "\n")
            handle.flush()
            try:
                os.fsync(handle.fileno())
            except (OSError, ValueError):  # pragma: no cover
                pass

    # -- the phases ---------------------------------------------------------

    def prepare(self) -> dict:
        """No runtime effects at all. A refusal here is not a rollback: nothing
        was activated, so there is nothing to undo (design §3.2)."""
        if self.refuse_prepare:
            return {"ok": False, "reason": self.refuse_prepare,
                    "identity": self.identity, "pid": os.getpid()}
        return {"ok": True, "identity": self.identity, "pid": os.getpid(),
                "effects": len(self.effects)}

    def _apply_one(self, effect: dict) -> None:
        # The mutation is in-memory only: the world is published once, by
        # `_publish_world` at the end of commit (issue #4402). The WAL record
        # still appends here, as each effect applies.
        world = self._world()
        referent = self._referent(effect)
        world[referent] = True
        # R-C8 (issue #538): the effect record must be written in the SAME
        # schema `recovery.py`/`settle_stranded` read, or a stranded
        # participant's own WAL is unreadable — recover's `_referent_key` calls
        # `World.key(inverse["op"])`, which does `op.get(...)` and raised
        # `AttributeError` on the old `{"op": "remove", ...}` string form. The
        # inverse is now a reconstructible boundary inverse: a `remove` call
        # descriptor recover can re-issue LIFO. `World.key(op)` is
        # `receiver:args[0]` == `{identity}:{name}` == `_referent(effect)`, so
        # recover seeds and pops exactly this referent. `undo_idempotent` marks
        # it item-309 `free`-tier (set-membership removal is idempotent), so a
        # second recovery pass re-issues it with no fence and never escalates.
        inverse = (None if not effect.get("reversible", True)
                   else {"reconstructible": True,
                         "undo_idempotent": True,
                         "op": {"receiver": self.identity,
                                "method": "remove",
                                "args": [effect["name"]]}})
        self.applied.append((effect, inverse))
        self._append({"record": "effect", "seq": len(self.applied),
                      "participant": self.identity,
                      "component": self.identity,
                      "label": referent,
                      "referent": referent,
                      "inverse": inverse,
                      "boundary": {"referent": "outlives-process"}})

    def _unwind(self, why: str) -> dict:
        """Our OWN local LIFO unwind, run in THIS process against THIS process's
        accumulator, then a re-read no-residue proof off the boundary state."""
        outstanding: list[str] = []
        for effect, inverse in reversed(self.applied):
            referent = self._referent(effect)
            if inverse is None:
                # An irreversible crossing: honestly residue, never claimed undone.
                outstanding.append(referent)
                self._append({"record": "residue", "participant": self.identity,
                              "referent": referent, "pid": os.getpid()})
                continue
            # The referent this inverse removes is derived from the effect, not
            # read off the inverse record — the inverse is now a recover-schema
            # call descriptor (R-C8), and `_referent(effect)` is the same
            # `{identity}:{name}` key both `_write_world` and recover use.
            # The pop is in-memory; the world is published once below.
            self._world().pop(referent, None)
            self._append({"record": "undo", "participant": self.identity,
                          "referent": referent, "pid": os.getpid()})
        self.applied = []
        # ONE atomic durable write for the whole unwind (issue #4402), before
        # the proof and the `aborted` record.
        self._publish_world()
        # the proof: re-read the boundary state and check nothing of ours is left
        world = self._read_world()
        left = sorted(k for k in world if k.startswith(f"{self.identity}:"))
        clean = not left and not outstanding
        self._append({"record": "aborted", "participant": self.identity,
                      "why": why, "clean": clean, "pid": os.getpid()})
        return {"clean": clean, "outstanding": sorted(set(outstanding) | set(left)),
                "proof": (f"{self.identity} unwound its own slice newest-first in "
                          f"pid {os.getpid()} and re-read the boundary state: "
                          + ("nothing of its own remains."
                             if clean else f"{len(left) + len(outstanding)} "
                                           "referent(s) remain."))}

    def commit(self) -> dict:
        """Apply this slice, in order. A failure mid-way is unwound HERE, LIFO,
        before we answer — the per-process half of the honest decomposition."""
        for index, effect in enumerate(self.effects):
            if self.fail_at is not None and index == self.fail_at:
                residue = self._unwind(f"local commit failed at step {index}")
                return {"ok": False, "identity": self.identity, "pid": os.getpid(),
                        "reason": (f"{self.identity}: applying "
                                   f"{effect['name']!r} failed at step {index}"),
                        "rolledBackLocally": True, "residue": residue}
            self._apply_one(effect)
        # ONE atomic durable write for the whole slice (issue #4402), placed
        # BEFORE the `activation-complete` record: a crash between the two
        # leaves a WAL without a completion, which recovery unwinds, rather
        # than a completion record over a world that was never published.
        self._publish_world()
        self._append({"record": "activation-complete",
                      "participant": self.identity,
                      "generation": self.generation,
                      "components": [e["name"] for e in self.effects]})
        return {"ok": True, "identity": self.identity, "pid": os.getpid(),
                "applied": [self._referent(e) for e in self.effects]}

    def abort(self) -> dict:
        if self.die_at_abort:
            os._exit(1)   # noqa: SLF001 — deliberately vanish mid-protocol
        residue = self._unwind("coordinator sent ABORT")
        return {"ok": True, "identity": self.identity, "pid": os.getpid(),
                "residue": residue}

    def status(self) -> dict:
        world = self._read_world()
        return {"ok": True, "identity": self.identity, "pid": os.getpid(),
                "applied": [self._referent(e) for e, _ in self.applied],
                "world": sorted(k for k in world
                                if k.startswith(f"{self.identity}:"))}


def main() -> None:
    # A terminal's Ctrl-C goes to the whole foreground process group, and this
    # process is the conductor's child in that group. Dying from it would
    # strand a committed slice exactly when the conductor, which handles the
    # same SIGINT, is about to ask for its unwind. The conductor decides what
    # an interrupt means; this process ends when its control channel closes.
    if hasattr(signal, "SIGINT"):
        signal.signal(signal.SIGINT, signal.SIG_IGN)
    spec = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
    participant = _Participant(spec)
    ops = {"prepare": participant.prepare, "commit": participant.commit,
           "abort": participant.abort, "status": participant.status}
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            command = json.loads(line)
        except json.JSONDecodeError:
            continue
        handler = ops.get(command.get("op"))
        reply = (handler() if handler is not None
                 else {"ok": False, "reason": f"unknown op {command.get('op')!r}"})
        sys.stdout.write(json.dumps(reply, sort_keys=True) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()

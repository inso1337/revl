"""`revl recover --procs`: the process groups a killed revl left running
(issue #3511).

A `ProcHost` row owns every child it starts, and its teardown ends them. A
revl that is killed (SIGKILL, a crash, the machine's OOM killer) runs no
teardown, and an `acquire` is not in the WAL, so its children keep running.
The row's table therefore writes the groups it holds to a sidecar file in
the user's state directory, `<state>/revl/proc/<session>.pgids` (`$XDG_STATE_HOME`,
else `~/.local/state`), when it starts a child and when it lets one go, and
removes the file when it closes. A file that is still there names a table
that never closed. A table keeps no file when that directory is under its
`cwd_under` or the file workspace root: a record a child (or the program's
file capability) could write would make an operator's `--kill` signal any
group of the user's.

This module reads those files. It reports each recorded group and, with
`kill=True`, ends the ones it can prove are the groups revl started: TERM to
the group, a grace period, then KILL. A group id is a process id, and the
system reuses process ids, so before signalling anything recover checks that
the group's leader (the process whose id is the group id) is alive, belongs
to this user, started inside the window the table recorded around its fork,
and still runs the program the table started. A process's start time does
not change, so a leader that started at another time is another process
that was given the same id: its group is left alone, and the recorded one is
known to be gone.

What is never signalled:
  * anything at all, with `kill=True`, unless the files were read from the
    state directory itself: a directory named on the command line is read
    and reported only;
  * a file whose owner revl is still running (its table is open, and its
    teardown owns its children);
  * a file, or the directory, this user does not own or others may reach
    (anything but owner-only permissions);
  * a record that is not well formed: a pgid that is not an integer above 1,
    or a fork window that is not finite, runs backwards, or is wider than
    `MAX_WINDOW_S` (a record that admits every start time proves nothing);
  * every record whose pgid appears more than once across all the files
    read. A table never holds two live children with one group id, and many
    narrow windows for one pgid would together cover any start time; and a
    file recording more than `MAX_GROUPS_PER_FILE` groups, whole;
  * a group whose leader now runs another program than the one recorded
    (it exec'd, or the record is wrong): reported with the command to end it
    by hand;
  * a group whose leader has ended while members of it still run. Its id
    cannot be given to a new group while a member is alive, but recover has
    no record of those members, so it cannot tell this group from one that
    took the id after the recorded group emptied. It is reported with the
    command to end it by hand.

The format is written by `backends/python/revl_shell_host.py` and
`backends/typescript/revl_shell_host_ts.ts`, which keep the same names.
"""

from __future__ import annotations

import json
import math
import os
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass

SIDECAR_SUFFIX = ".pgids"
SIDECAR_VERSION = 1

# A recorded fork window is taken from the wall clock, and `ps` reports a
# start time in whole seconds, so the leader's start time is compared with
# this much slack on each side.
START_SLACK_S = 1.0
# The widest fork window a record may hold: the time between the table's
# clock reading just before the fork and the one just after. A real fork
# takes milliseconds; a wider window is refused, so a record cannot claim
# every start time.
MAX_WINDOW_S = 2.0
# The most groups one file may record. A table holds one entry per live
# child; a file past this is refused whole.
MAX_GROUPS_PER_FILE = 4096
# TERM, then this long for the group to go, then KILL.
KILL_GRACE_S = 1.0


def default_dir() -> str:
    """The sidecar directory: `revl/proc` under `$XDG_STATE_HOME`, else
    `~/.local/state`. The host tables write there and nowhere else."""
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "revl", "proc")


def sidecar_dir(root: str | None) -> str:
    """The directory to read: `root` when one is given, else `default_dir()`."""
    return os.path.abspath(root) if root else default_dir()


def _is_state_dir(directory: str) -> bool:
    return os.path.realpath(directory) == os.path.realpath(default_dir())


@dataclass(frozen=True)
class Proc:
    pid: int
    pgid: int
    uid: int
    started: float          # epoch seconds, whole seconds as `ps` gives them
    comm: str               # the command name `ps -o comm=` gives


def _parse_lstart(text: str) -> float | None:
    try:
        return time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def processes() -> list[Proc]:
    """Every process on the system, from `ps` (in the C locale, so the start
    time parses the same everywhere)."""
    done = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,uid=,lstart=,comm="],
        capture_output=True, text=True, check=False,
        env={"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)})
    if done.returncode != 0 or not done.stdout.strip():
        # An empty table would read every recorded group as ended, and
        # `--kill` would then drop records of groups that still run.
        raise OSError(f"cannot list processes with `ps`: {done.stderr.strip() or 'no output'}")
    out: list[Proc] = []
    for line in done.stdout.splitlines():
        parts = line.split(None, 8)
        if len(parts) < 8:
            continue
        try:
            pid, pgid, uid = int(parts[0]), int(parts[1]), int(parts[2])
        except ValueError:
            continue
        started = _parse_lstart(" ".join(parts[3:8]))
        if started is None:
            continue
        out.append(Proc(pid, pgid, uid, started,
                        parts[8] if len(parts) > 8 else ""))
    return out


def _within(started: float, low: float, high: float) -> bool:
    return low - START_SLACK_S <= started <= high + START_SLACK_S


def _untrusted(path: str, *, directory: bool = False) -> str | None:
    """Why the sidecar file (or the directory holding them) at `path` is not
    read, or None. A link is not followed."""
    try:
        info = os.lstat(path)
    except OSError as exc:
        return str(exc)
    if directory and not stat.S_ISDIR(info.st_mode):
        return "it is not a directory"
    if not directory and not stat.S_ISREG(info.st_mode):
        return "it is not a regular file"
    if info.st_uid != os.geteuid():
        return "another user owns it"
    if info.st_mode & 0o077:
        return "its permissions are not owner only"
    return None


def _owner_running(owner: dict, procs: dict[int, Proc]) -> bool:
    """True when the revl that wrote the file is still alive: its pid is a
    live process that started no later than the table opened. A process
    given that pid after the writer died started after it."""
    try:
        pid, opened = int(owner["pid"]), float(owner["opened"])
    except (KeyError, TypeError, ValueError):
        return False
    proc = procs.get(pid)
    return proc is not None and proc.started <= opened + START_SLACK_S


def _same_program(comm: str, program: str) -> bool:
    """True when `ps -o comm=` names the recorded program: its basename, or
    on Linux the first 15 bytes of it (the kernel's command name is cut
    there). On macOS `comm` is argv[0] as given, which for a table's child
    is the name or path that resolved to `program`."""
    have = os.path.basename(comm.strip())
    want = os.path.basename(program)
    if not have or not want:
        return False
    return have == want or (len(have) == 15 and want.startswith(have))


def _well_formed(group) -> str | None:
    """Why a recorded group cannot be acted on, or None."""
    if not isinstance(group, dict):
        return "a group entry is not an object"
    pgid = group.get("pgid")
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 1:
        return f"pgid {pgid!r} is not a process group id"
    low, high = group.get("started"), group.get("spawned")
    if not all(isinstance(t, (int, float)) and not isinstance(t, bool)
               and math.isfinite(t) for t in (low, high)):
        return "its fork window is not two finite times"
    if high < low:
        return "its fork window runs backwards"
    if high - low > MAX_WINDOW_S:
        return (f"its fork window is {high - low:.3g} s wide; a record wider "
                f"than {MAX_WINDOW_S:g} s proves no start time")
    if not isinstance(group.get("program"), str) or not group["program"]:
        return "it names no program"
    return None


def _pgid_of(group):
    pgid = group.get("pgid") if isinstance(group, dict) else None
    return pgid if isinstance(pgid, int) and not isinstance(pgid, bool) else None


def _classify(group, procs: list[Proc], by_pid: dict[int, Proc],
              repeated: frozenset = frozenset()) -> dict:
    """One recorded group against the live process table. `repeated` holds
    the pgids recorded more than once across the files read."""
    why = _well_formed(group)
    if why is None and _pgid_of(group) in repeated:
        why = ("its pgid is recorded more than once across the sidecars; a "
               "table never holds two live children with one group id")
    if why is not None:
        pgid = group.get("pgid") if isinstance(group, dict) else None
        return {"pgid": pgid if isinstance(pgid, int) else None, "argv0": "",
                "program": "", "members": [], "state": "untrusted-record", "why": why}
    pgid = group["pgid"]
    row = {"pgid": pgid, "argv0": str(group.get("argv0", "")),
           "program": group["program"]}
    members = [p for p in procs if p.pgid == pgid]
    row["members"] = [p.pid for p in members]
    if not members:
        row["state"] = "gone"
        return row
    leader = by_pid.get(pgid)
    if leader is None or leader.pgid != pgid:
        row["state"] = "leaderless"
        return row
    low, high = float(group["started"]), float(group["spawned"])
    if leader.uid != os.geteuid() or not _within(leader.started, low, high):
        # Another process holds the id now: the recorded group is gone.
        row["state"] = "reused"
        return row
    if not _same_program(leader.comm, row["program"]):
        row["state"] = "mismatch"
        row["comm"] = leader.comm
        return row
    row["state"] = "orphaned"
    return row


def _group_empty(pgid: int) -> bool:
    """No process is left in the group. A group that refuses the probe
    (EPERM) still has members: on macOS a group whose members have all
    exited but are not yet reaped (zombies) answers EPERM, not ESRCH."""
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _signal(pgid: int, sig: int) -> str:
    """"sent", "gone" (no member left) or "refused" (members, none of them
    signallable: exited and not yet reaped, or another user's)."""
    try:
        os.killpg(pgid, sig)
        return "sent"
    except ProcessLookupError:
        return "gone"
    except PermissionError:
        return "refused"


def _wait_empty(pgid: int, seconds: float) -> bool:
    """Poll every 10 ms, up to `seconds`, for the group to empty."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if _group_empty(pgid):
            return True
        time.sleep(0.01)
    return _group_empty(pgid)


def _end_group(pgid: int) -> bool:
    """TERM the group, wait up to the grace for it to empty, then KILL what
    is left and wait again. The group is polled every 10 ms and is never
    signalled again once it was seen empty, so the id is not signalled after
    it is free. True when the group is gone.

    A refused signal is not a failure by itself: a leader that dies of the
    TERM is a zombie until it is reaped, and on macOS a group holding only
    zombies refuses every signal (EPERM). So the SIGCONT that follows the
    TERM may be refused, and a refused TERM or KILL is followed by the same
    bounded wait for the group to empty; only a group still holding members
    at the end of it is reported as not killed."""
    first = _signal(pgid, signal.SIGTERM)
    if first == "gone":
        return True
    if first == "sent":
        _signal(pgid, signal.SIGCONT)   # a stopped group must see the TERM
    if _wait_empty(pgid, KILL_GRACE_S):
        return True
    if _signal(pgid, signal.SIGKILL) == "gone":
        return True
    return _wait_empty(pgid, KILL_GRACE_S)


def _rewrite(path: str, document: dict, groups: list[dict]) -> None:
    """Keep only `groups` in the file, or remove it when none is left."""
    if not groups:
        try:
            os.unlink(path)
        except OSError:
            pass
        try:
            os.rmdir(os.path.dirname(path))
        except OSError:
            pass
        return
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-",
                               suffix=SIDECAR_SUFFIX)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({**document, "groups": groups}, handle)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def recover_procs(root: str | None, *, kill: bool = False,
                  snapshot=processes) -> dict:
    """Read every sidecar in `root` (the state directory when None) and
    report the groups it records. With `kill`, and only when the directory
    read is the state directory, end each group proven to be the one revl
    started, and drop from the files the groups that are gone (ended,
    killed, or their id now someone else's). Otherwise nothing is changed.

    The report: `{"dir", "files": [...], "residue": bool}`. Each file is
    `{"file", "state", ...}`, `state` being "owner-running", "untrusted",
    "unreadable" or "orphaned" (its writer is gone); an orphaned file lists
    its `groups`, each with a `state`: "gone", "reused", "orphaned" (alive
    and proven), "killed", "kill-failed", "leaderless", "mismatch" (the
    leader runs another program) or "untrusted-record". `kill_refused` says
    why `kill` was not acted on, when it was not. `residue` is true while a
    group that may be revl's is still running or a record could not be
    read."""
    directory = sidecar_dir(root)
    report: dict = {"dir": directory, "files": [], "residue": False}
    if kill and not _is_state_dir(directory):
        report["kill_refused"] = (f"--kill acts only on records in the state "
                                  f"directory {default_dir()}; these are reported only")
        kill = False
    if not os.path.lexists(directory):
        return report
    why = _untrusted(directory, directory=True)
    if why is not None:
        report["files"].append({"file": directory, "state": "untrusted", "why": why})
        report["residue"] = True
        return report
    names = sorted(n for n in os.listdir(directory)
                   if n.endswith(SIDECAR_SUFFIX) and not n.startswith("."))
    if not names:
        return report
    procs = snapshot()
    by_pid = {p.pid: p for p in procs}
    # First every file is read, so a pgid recorded in two places (two files,
    # or twice in one) is known before any record is acted on.
    read: list[tuple[str, dict, dict | None, list]] = []
    seen: dict[int, int] = {}
    for name in names:
        path = os.path.join(directory, name)
        entry: dict = {"file": path}
        report["files"].append(entry)
        why = _untrusted(path)
        if why is not None:
            entry.update(state="untrusted", why=why)
            report["residue"] = True
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                document = json.load(handle)
            if document.get("revl_proc") != SIDECAR_VERSION:
                raise ValueError(f"not a version {SIDECAR_VERSION} process sidecar")
            groups = list(document.get("groups") or [])
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            entry.update(state="unreadable", why=str(exc))
            report["residue"] = True
            continue
        if len(groups) > MAX_GROUPS_PER_FILE:
            entry.update(state="untrusted",
                         why=f"it records {len(groups)} groups, above the "
                             f"{MAX_GROUPS_PER_FILE} a table could hold")
            report["residue"] = True
            continue
        for group in groups:
            pgid = _pgid_of(group)
            if pgid is not None:
                seen[pgid] = seen.get(pgid, 0) + 1
        read.append((path, entry, document, groups))
    repeated = frozenset(pgid for pgid, n in seen.items() if n > 1)
    for path, entry, document, groups in read:
        rows = [_classify(g, procs, by_pid, repeated) for g in groups]
        if _owner_running(document.get("owner") or {}, by_pid):
            entry.update(state="owner-running",
                         owner=(document.get("owner") or {}).get("pid"))
            continue
        entry["state"] = "orphaned"
        entry["groups"] = rows
        if kill:
            for row in rows:
                if row["state"] == "orphaned":
                    row["state"] = "killed" if _end_group(row["pgid"]) else "kill-failed"
            kept = [g for g, row in zip(groups, rows)
                    if row["state"] in _STILL_THERE]
            _rewrite(path, document, kept)
        if any(row["state"] in _STILL_THERE + ("orphaned",) for row in rows):
            report["residue"] = True
    return report


# What may still be revl's after a kill: kept in the file, and residue.
_STILL_THERE = ("leaderless", "kill-failed", "mismatch", "untrusted-record")


def _q(text: str) -> str:
    return json.dumps(text)


def render(report: dict) -> str:
    """The human report: one line per recorded group, then a verdict."""
    lines = [f"process sidecars in {report['dir']}"]
    if report.get("kill_refused"):
        lines.append(f"  not killing: {report['kill_refused']}")
    if not report["files"]:
        lines.append("  none: no table was left open")
    for entry in report["files"]:
        state = entry["state"]
        if state == "owner-running":
            lines.append(f"  {entry['file']}: its revl (pid {entry.get('owner')}) is "
                         "still running; its teardown owns these groups")
            continue
        if state in ("untrusted", "unreadable"):
            lines.append(f"  {entry['file']}: not read: {entry.get('why')}")
            continue
        lines.append(f"  {entry['file']}: its revl is gone")
        for row in entry.get("groups") or []:
            s = row["state"]
            if s == "untrusted-record":
                lines.append(f"    untrusted record (group {row['pgid']}): {row['why']}; "
                             "not acted on")
                continue
            what = f"group {row['pgid']} ({_q(row['argv0'])})"
            if s == "gone":
                lines.append(f"    {what}: ended")
            elif s == "reused":
                lines.append(f"    {what}: ended; the id now belongs to a process "
                             "revl did not start, which is left alone")
            elif s == "orphaned":
                lines.append(f"    {what}: STILL RUNNING ({len(row['members'])} "
                             "process(es)); `revl recover --procs ... --kill` ends it")
            elif s == "killed":
                lines.append(f"    {what}: was still running; killed")
            elif s == "kill-failed":
                lines.append(f"    {what}: was still running; could not be killed")
            elif s == "mismatch":
                lines.append(f"    {what}: its leader now runs {_q(row['comm'])}, not "
                             f"{_q(row['program'])}; recover does not signal it "
                             f"(`kill -TERM -{row['pgid']}` ends it if it is revl's)")
            elif s == "leaderless":
                lines.append(f"    {what}: its leader has ended and "
                             f"{len(row['members'])} process(es) of the group still "
                             "run; recover cannot prove the group is the one revl "
                             f"started, so it does not signal it (`kill -TERM -{row['pgid']}` "
                             "ends it if it is)")
    lines.append("RESIDUE LEFT" if report["residue"] else "no process residue")
    return "\n".join(lines)

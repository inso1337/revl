"""`revl recover --procs`: the process groups a killed revl left running
(issue #3511).

A `ProcHost` row owns every child it starts, and its teardown ends them. A
revl that is killed (SIGKILL, a crash, the machine's OOM killer) runs no
teardown, and an `acquire` is not in the WAL, so its children keep running.
The row's table therefore writes the groups it holds to a sidecar file,
`<cwd_under>/.revl-proc/<session>.pgids` (or `revl/proc` under the user's
state directory for a row with no `cwd_under`, or one revl cannot write in),
when it starts a child and
when it lets one go, and removes the file when it closes. A file that is
still there names a table that never closed.

This module reads those files. It reports each recorded group and, with
`kill=True`, ends the ones it can prove are the groups revl started: TERM to
the group, a grace period, then KILL. A group id is a process id, and the
system reuses process ids, so before signalling anything recover checks that
the group's leader (the process whose id is the group id) is alive, belongs
to this user, and started inside the window the table recorded around its
fork. A process's start time does not change, so a leader that started at
another time is another process that was given the same id: its group is
left alone, and the recorded one is known to be gone.

What is never signalled:
  * a file whose owner revl is still running (its table is open, and its
    teardown owns its children);
  * a file this user does not own, or that others may write, so a sidecar
    planted by someone else names nothing to kill;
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
import os
import signal
import stat
import subprocess
import tempfile
import time
from dataclasses import dataclass

SIDECAR_DIR = ".revl-proc"
SIDECAR_SUFFIX = ".pgids"
SIDECAR_VERSION = 1

# A recorded fork window is taken from the wall clock, and `ps` reports a
# start time in whole seconds, so the leader's start time is compared with
# this much slack on each side.
START_SLACK_S = 1.0
# TERM, then this long for the group to go, then KILL.
KILL_GRACE_S = 1.0


def default_dir() -> str:
    """The sidecar directory of a row with no `cwd_under` (or one revl cannot
    write in): `revl/proc` under `$XDG_STATE_HOME`, else `~/.local/state`. The
    host tables pick the same."""
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "revl", "proc")


def sidecar_dir(root: str | None) -> str:
    """The directory to read: `<root>/.revl-proc`, `root` itself when it is
    already one, or `default_dir()` when no root is given."""
    if not root:
        return default_dir()
    root = os.path.abspath(root)
    if os.path.basename(os.path.normpath(root)) == SIDECAR_DIR:
        return root
    return os.path.join(root, SIDECAR_DIR)


@dataclass(frozen=True)
class Proc:
    pid: int
    pgid: int
    uid: int
    started: float          # epoch seconds, whole seconds as `ps` gives them
    command: str


def _parse_lstart(text: str) -> float | None:
    try:
        return time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
    except (ValueError, OverflowError):
        return None


def processes() -> list[Proc]:
    """Every process on the system, from `ps` (in the C locale, so the start
    time parses the same everywhere)."""
    done = subprocess.run(
        ["ps", "-A", "-o", "pid=,pgid=,uid=,lstart=,command="],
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
    if info.st_mode & (stat.S_IWGRP | stat.S_IWOTH):
        return "other users may write it"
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


def _classify(group: dict, procs: list[Proc], by_pid: dict[int, Proc]) -> dict:
    """One recorded group against the live process table."""
    pgid = int(group["pgid"])
    row = {"pgid": pgid, "argv0": str(group.get("argv0", "")),
           "program": str(group.get("program", ""))}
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
    row["state"] = "orphaned"
    return row


def _group_empty(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def _end_group(pgid: int) -> bool:
    """TERM the group, wait up to the grace for it to empty, then KILL what
    is left. The group is polled every 10 ms and is never signalled again
    once it was seen empty, so the id is not signalled after it is free.
    True when the group is gone."""
    try:
        os.killpg(pgid, signal.SIGTERM)
        os.killpg(pgid, signal.SIGCONT)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < deadline:
        if _group_empty(pgid):
            return True
        time.sleep(0.01)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + KILL_GRACE_S
    while time.monotonic() < deadline:
        if _group_empty(pgid):
            return True
        time.sleep(0.01)
    return False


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
    """Read every sidecar under `root` (see `sidecar_dir`) and report the
    groups it records. With `kill`, end each group proven to be the one
    revl started, and drop from the files the groups that are gone (ended,
    killed, or their id now someone else's). Without it nothing is changed.

    The report: `{"dir", "files": [...], "residue": bool}`. Each file is
    `{"file", "state", ...}`, `state` being "owner-running", "untrusted",
    "unreadable" or "orphaned" (its writer is gone); an orphaned file lists
    its `groups`, each with a `state`: "gone", "reused", "orphaned" (alive
    and proven), "killed", "kill-failed" or "leaderless". `residue` is true
    while a group that may be revl's is still running or a file could not
    be read."""
    directory = sidecar_dir(root)
    report: dict = {"dir": directory, "files": [], "residue": False}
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
            rows = [_classify(g, procs, by_pid) for g in groups]
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
            entry.update(state="unreadable", why=str(exc))
            report["residue"] = True
            continue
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
                    if row["state"] in ("leaderless", "kill-failed")]
            _rewrite(path, document, kept)
        if any(row["state"] in ("orphaned", "leaderless", "kill-failed")
               for row in rows):
            report["residue"] = True
    return report


def _q(text: str) -> str:
    return json.dumps(text)


def render(report: dict) -> str:
    """The human report: one line per recorded group, then a verdict."""
    lines = [f"process sidecars in {report['dir']}"]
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
            what = f"group {row['pgid']} ({_q(row['argv0'])})"
            s = row["state"]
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
            elif s == "leaderless":
                lines.append(f"    {what}: its leader has ended and "
                             f"{len(row['members'])} process(es) of the group still "
                             "run; recover cannot prove the group is the one revl "
                             f"started, so it does not signal it (`kill -TERM -{row['pgid']}` "
                             "ends it if it is)")
    lines.append("RESIDUE LEFT" if report["residue"] else "no process residue")
    return "\n".join(lines)

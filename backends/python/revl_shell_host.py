"""Py-tier host support for `stdlib/shell.rvl` (roadmap item 252, issue #3511).

Two host surfaces back the shell module's externs:

  * `run_opaque(cmd)`: the honest, irreversible `emission` fallback. A command
    the pure classifier could not prove fs-local (`revl_shell_classify`) is run
    verbatim through the system shell, exactly as `sh -c` always did: one opaque
    crossing, no witness, no inverse. Unchanged by #3511.

  * the process table (issue #3511): `open_table`, `close_table`, `run_argv`,
    `run_all`, `start`, `signal`, `wait`, `read_out`. These back the `ProcHost`
    provider row. A command is an argv list and is never joined into a shell
    line; the row's `allow` config bounds argv[0] before anything is forked;
    the environment and the working directory are the command's own, stated
    explicitly; every child runs in its own session and process group, so a
    timeout or a close signals the whole group (the children of
    `["sh", "-c", ...]` die with it).

Crash residue: a table writes the process groups it holds to a sidecar file,
`<state>/revl/proc/<session>.pgids` (`state_dir`), when it starts a child and
when it lets one go, and removes the file when it closes. A revl
that is killed cannot close its table, so the file outlives it, and
`revl recover --procs` reads it to report, and with `--kill` end, the groups
left running (`src/revl/proc_residue.py`). No file is kept when the state
directory is under `cwd_under` or the file workspace root, where a record
could be planted.

`classify(cmd)` is re-exported from `revl_shell_classify` so the `@py` extern
body in `stdlib/shell.rvl` is a one-line delegation.

Kept in `backends/python` (on the emitted module's `sys.path`, like
`revl_fs_workspace`) so an `@py` body can `import revl_shell_host`.
"""

from __future__ import annotations

import json
import os
import itertools
import shutil
import signal as _signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor

# Re-export the pure classifier so `stdlib/shell.rvl`'s `classify` extern body is
# a single delegation. The classifier itself lives in its own module so it stays
# importable and testable with zero host/IO dependencies (it is pure).
from revl_shell_classify import classify  # noqa: F401  (re-exported)


def run_opaque(cmd: str) -> str:
    """Run `cmd` through the system shell and return its captured stdout — the
    opaque `emission` path for a command the classifier did not lower.

    This is deliberately the whole, unreduced shell: `shell=True`, no argument
    parsing, no confinement. It is reached ONLY for commands the classifier
    returned an `emission` verdict for, i.e. exactly the residue item 252 leaves
    behind. stderr is folded into the returned text so a failing command's
    diagnostics are visible to the operator who approved the one prompt."""
    completed = subprocess.run(
        cmd,
        shell=True,
        capture_output=True,
        text=True,
    )
    out = completed.stdout
    if completed.stderr:
        out = out + completed.stderr
    return out


# ------------------------------------------------------------ the process table
#
# One table per `ProcHost` row: the row's single `acquire` (`proc_open`) makes
# it and its undo (`proc_close`) ends every child it started. The ts tier
# (`backends/typescript/revl_shell_host_ts.ts`) keeps the same rules, the same
# bounds and the same error sentences.

# What each captured stream holds unconsumed. Past it the bytes are read and
# dropped (the child never blocks on a full pipe) and one closing line says how
# many.
OUT_BOUND = 16 * 1024 * 1024
# A close sends TERM to each live group, waits this long, then sends KILL.
CLOSE_GRACE_S = 1.0
# How long a finished leader's output may still take to arrive.
DRAIN_GRACE_S = 1.0
_CHUNK = 65536

_SIGNALS = {"Term": _signal.SIGTERM, "Kill": _signal.SIGKILL,
            "Stop": _signal.SIGSTOP, "Cont": _signal.SIGCONT}

# The process groups a close had to kill: the teardown residue. A close appends
# here, and `revl run`'s teardown and an MCP session's unload take it
# (`take_residue`), so a child left running at teardown is reported, then reaped.
_RESIDUE: list[dict] = []
_RESIDUE_LOCK = threading.Lock()


def take_residue() -> list[dict]:
    """The child groups closes killed since the last call, oldest first, and
    forget them. Each is `{"pgid", "argv0", "leader"}`, `leader` being
    "running" (the started process itself was alive) or "reaped" (it had
    ended, and other members of its group were still alive)."""
    with _RESIDUE_LOCK:
        taken = list(_RESIDUE)
        _RESIDUE.clear()
    return taken


def residue_line(record: dict) -> str:
    """The one sentence a teardown prints for a killed group."""
    if record.get("leader") == "running":
        what = "was still running at teardown"
    else:
        what = "had ended, and its process group was still running at teardown"
    line = (f'child {_q(str(record.get("argv0")))} (process group {record.get("pgid")}) '
            f"{what}; the group was killed")
    if record.get("no_sidecar"):
        line += (f"; this table kept no crash record ({record['no_sidecar']}), so "
                 "`revl recover --procs` could not have found it")
    return line


# ------------------------------------------------------------------ the checks
#
# `allow` arrives as the compiler lowers the boot contract's bound grammar
# (`Parser._bound_spec`): `{"kind": "under", "prefix"}` for `under "<prefix>"`
# and `{"kind": "in", "values"}` for `in [...]`. `open_table` refuses any other
# shape, so a host config that bypassed the parser is held to the same rules.

# The longest bound a command may state: 24 hours.
MAX_TIMEOUT_MS = 24 * 60 * 60 * 1000


def _under(value: str, prefix: str) -> str | None:
    """Why `value` escapes `under "<prefix>"`, or None. The boot contract's
    lexical rule (`revl.run._under_violation`), kept here because a host body
    does not import the compiler."""
    parts = [p for p in value.replace("\\", "/").split("/") if p]
    if any(part == ".." for part in parts):
        return "it walks up out of the prefix with `..`"
    if os.path.isabs(value) != os.path.isabs(prefix):
        return "one of the two is absolute and the other is not"
    norm_v = os.path.normpath(value)
    norm_p = os.path.normpath(prefix)
    if norm_v == norm_p or norm_v.startswith(norm_p.rstrip(os.sep) + os.sep):
        return None
    return "it is outside the prefix"


def _q(text: str) -> str:
    return json.dumps(text)


def _bounds(allow) -> list[tuple[str, object]]:
    """The row's `allow`, checked: `("under", prefix)` and `("in", [values])`.
    Raises ValueError, which fails the row's acquire by name. An `under`
    prefix must be absolute; an `in` value is a bare name or an absolute
    path, never a relative path a working directory could redirect."""
    out: list[tuple[str, object]] = []
    for entry in allow or []:
        kind = entry.get("kind") if isinstance(entry, dict) else None
        if kind == "under" and isinstance(entry.get("prefix"), str):
            prefix = entry["prefix"]
            if not os.path.isabs(prefix):
                raise ValueError(f'allow: `under "{prefix}"` is a relative prefix; '
                                 "a prefix is an absolute path")
            out.append(("under", prefix))
        elif kind == "in" and isinstance(entry.get("values"), list):
            values = entry["values"]
            for value in values:
                if not isinstance(value, str) or not value:
                    raise ValueError(f"allow: `in` holds {_q(str(value))}, which is "
                                     "not a program name or path")
                if "/" in value and not os.path.isabs(value):
                    raise ValueError(f"allow: `in` holds {_q(value)}, a relative path; "
                                     "name a program or give an absolute path")
            out.append(("in", [os.path.normpath(v) if "/" in v else v for v in values]))
        else:
            raise ValueError(f"allow: {_q(repr(entry))} is not a bound; write "
                             '`under "<prefix>"` or `in [...]`')
    return out


def _render_allow(bounds: list[tuple[str, object]]) -> str:
    if not bounds:
        return "nothing (the row's `allow` is empty)"
    return ", ".join(f'under "{arg}"' if kind == "under"
                     else "in [" + ", ".join(_q(v) for v in arg) + "]"
                     for kind, arg in bounds)


class _Refused(Exception):
    """A command refused before anything was forked."""


def _which(name: str) -> str | None:
    """`name` on the absolute entries of the PATH of the process running revl,
    as an absolute path. A relative entry (`.`, `bin`) is skipped: it would be
    read against the working directory the command chooses."""
    for entry in os.environ.get("PATH", os.defpath).split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        candidate = os.path.join(entry, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return os.path.abspath(candidate)
    return None


def _program(bounds: list[tuple[str, object]], argv0: str) -> str:
    """The absolute path to execute for argv[0], or `_Refused`.

    A path (argv[0] holds a `/`) must be absolute; it is admitted when it is
    under an `under` prefix or listed by an `in`, and the normalised path that
    was checked is the one executed. A bare name is admitted only by an `in`
    listing it, and is looked up now on revl's own PATH (`_which`), never on
    the PATH the command gives its child, so neither the command's
    environment nor its working directory can swap in another program."""
    refused = (f"argv[0] {_q(argv0)} is outside the row's allow bound: "
               f"it admits {_render_allow(bounds)}")
    if "/" in argv0:
        if not os.path.isabs(argv0):
            raise _Refused(f"argv[0] {_q(argv0)} is a relative path; give an "
                           "absolute path or a bare name")
        if ".." in argv0.split("/"):
            raise _Refused(refused)
        path = os.path.normpath(argv0)
        for kind, arg in bounds:
            if kind == "under" and _under(path, arg) is None:
                return path
            if kind == "in" and path in arg:
                return path
        raise _Refused(refused)
    if not any(kind == "in" and argv0 in arg for kind, arg in bounds):
        raise _Refused(refused)
    found = _which(argv0)
    if found is None:
        raise _Refused(f"argv[0] {_q(argv0)} is not found on the PATH of the revl process")
    return found


def _plan(table: "Table", cmd: dict) -> tuple[str, list[str], str, dict, float, bool]:
    """Check one command against the row and return what to spawn:
    `(program, argv, cwd, env, timeout_s, merge_err)`. Raises `_Refused` with
    the sentence the program gets as `Err`. Nothing here forks."""
    argv = [str(a) for a in (cmd.get("argv") or [])]
    if not argv or not argv[0]:
        raise _Refused("argv is empty: name the program as argv[0]")
    if any("\0" in a for a in argv):
        raise _Refused("an argv item holds a NUL byte")
    program = _program(table.allow, argv[0])
    timeout_ms = int(cmd.get("timeout_ms") or 0)
    if timeout_ms <= 0:
        raise _Refused("timeout_ms must be above 0: there is no unbounded run")
    if timeout_ms > MAX_TIMEOUT_MS:
        raise _Refused(f"timeout_ms {timeout_ms} is above the {MAX_TIMEOUT_MS} ms "
                       "(24 hour) maximum")
    cwd = str(cmd.get("cwd") or "")
    if not cwd:
        if not table.cwd_under:
            raise _Refused("no working directory: set the command's cwd or the "
                           "row's cwd_under")
        cwd = table.cwd_under
    else:
        if not os.path.isabs(cwd) or "\0" in cwd:
            raise _Refused(f"cwd {_q(cwd)} is not an absolute path")
        if ".." in cwd.split("/"):
            raise _Refused(f"cwd {_q(cwd)} walks up with `..`")
        # Resolved, symlinks included, so a link inside `cwd_under` cannot
        # lead out of it; the resolved directory is the one the child gets.
        cwd = os.path.realpath(cwd)
        if table.cwd_under:
            why = _under(cwd, table.cwd_under)
            if why is not None:
                raise _Refused(f"cwd {_q(str(cmd.get('cwd')))} is outside the row's "
                               f'cwd_under "{table.cwd_under}": {why}')
    given = cmd.get("env") or {}
    pairs = given.items() if hasattr(given, "items") else given
    env: dict[str, str] = dict(os.environ) if cmd.get("inherit_env") else {}
    for key, value in pairs:
        key, value = str(key), str(value)
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise _Refused(f"env key {_q(key)} is not a variable name")
        env[key] = value
    return (program, argv, cwd, env, timeout_ms / 1000.0,
            bool(cmd.get("merge_err")))


# ------------------------------------------------------------------ one child

class _Stream:
    """One captured pipe: read on its own thread into a bounded buffer, so a
    child nobody reads never blocks on a full pipe."""

    def __init__(self, pipe):
        self.buf = bytearray()
        self.dropped = 0
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._drain, args=(pipe,), daemon=True)
        self.thread.start()

    def _drain(self, pipe) -> None:
        try:
            while True:
                chunk = pipe.read1(_CHUNK) if hasattr(pipe, "read1") else pipe.read(_CHUNK)
                if not chunk:
                    break
                with self.lock:
                    # bounded by what is held now: `take` frees room
                    room = max(0, OUT_BOUND - len(self.buf))
                    self.buf += chunk[:room]
                    self.dropped += max(0, len(chunk) - room)
        except (OSError, ValueError):
            pass
        finally:
            with self.lock:
                if self.dropped:
                    self.buf += (f"\n[{self.dropped} bytes dropped past the "
                                 f"{OUT_BOUND}-byte capture bound]\n").encode()
            try:
                pipe.close()
            except OSError:
                pass

    def take(self, most: int | None = None) -> str:
        """Consume up to `most` bytes (all when None), cut back to a whole
        UTF-8 character, decoded."""
        with self.lock:
            n = len(self.buf) if most is None else min(max(0, most), len(self.buf))
            n = _utf8_cut(self.buf, n)
            data = bytes(self.buf[:n])
            del self.buf[:n]
        return data.decode("utf-8", errors="replace")

    def settle(self, seconds: float) -> None:
        self.thread.join(seconds)


def _utf8_cut(buf: bytearray, n: int) -> int:
    """`n`, moved back so `buf[:n]` does not end inside a UTF-8 character
    (unless the buffer itself ends there)."""
    if n >= len(buf) or n <= 0:
        return n
    back = n
    while back > 0 and back > n - 4 and (buf[back] & 0xC0) == 0x80:
        back -= 1
    return back if back > 0 else n


class _Child:
    def __init__(self, cid: int, popen: subprocess.Popen, argv0: str,
                 timeout_s: float):
        self.id = cid
        self.popen = popen
        self.pgid = popen.pid           # start_new_session: the leader's pid
        self.argv0 = argv0
        self.started = time.monotonic()
        self.deadline = self.started + timeout_s
        self.timed_out = False
        self.ended_ms: int | None = None
        self.program = argv0
        self.spawn_window = (0.0, 0.0)
        self.out = _Stream(popen.stdout)
        self.err = _Stream(popen.stderr) if popen.stderr is not None else None
        self.lock = threading.Lock()
        self.timer = threading.Timer(timeout_s, self._expire)
        self.timer.daemon = True
        self.timer.start()

    def _expire(self) -> None:
        """The command's bound ran out: kill its whole group."""
        with self.lock:
            if self.popen.poll() is not None:
                return
            self.timed_out = True
            _killpg(self.pgid, _signal.SIGKILL)

    def poll_until(self, deadline: float) -> bool:
        """Wait for the leader to end, until `deadline` (monotonic). True when
        it ended (and is reaped)."""
        pause = 0.002
        while True:
            if self.popen.poll() is not None:
                if self.ended_ms is None:
                    self.ended_ms = int((time.monotonic() - self.started) * 1000)
                    self.timer.cancel()
                return True
            now = time.monotonic()
            if now >= deadline:
                return False
            time.sleep(min(pause, deadline - now))
            pause = min(pause * 2, 0.05)

    def outcome(self) -> dict:
        rc = self.popen.returncode
        if self.timed_out:
            kind, code = "timed_out", 0
        elif rc is not None and rc < 0:
            kind, code = "signaled", -rc
        else:
            kind, code = "exited", int(rc or 0)
        return {"kind": kind, "code": code, "out": self.out.take(),
                "err": self.err.take() if self.err is not None else "",
                "ms": int(self.ended_ms or 0)}

    def settle(self, seconds: float) -> None:
        self.out.settle(seconds)
        if self.err is not None:
            self.err.settle(seconds)


def _killpg(pgid: int, sig: int) -> bool:
    """Signal a whole process group. False when no member is left."""
    try:
        os.killpg(pgid, sig)
        return True
    except (ProcessLookupError, PermissionError):
        return False


def _group_alive(pgid: int) -> bool:
    return _killpg(pgid, 0)


# ------------------------------------------------------------ the pgid sidecar
#
# The format is shared with the ts table and read by `revl recover --procs`
# (`src/revl/proc_residue.py`, which keeps the same names):
#
#   {"revl_proc": 1,
#    "owner": {"pid": <revl's pid>, "opened": <epoch s the table opened>},
#    "groups": [{"pgid", "argv0", "program",
#                "started": <epoch s just before the fork>,
#                "spawned": <epoch s just after it>}]}
#
# `started`..`spawned` brackets the leader's start time, which recover checks
# against the live process before it signals anything, so a group id the
# system has since given to another process is never killed.
#
# The file lives only in the user's state directory, made owner only, never
# under `cwd_under`: that is the children's own working tree, and a record
# they could write would let them point recovery at any group of the user's.

SIDECAR_SUFFIX = ".pgids"
SIDECAR_VERSION = 1
_SESSIONS = itertools.count(1)


def state_dir() -> str:
    """`revl/proc` under the user's state directory (`$XDG_STATE_HOME`, else
    `~/.local/state`)."""
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    return os.path.join(state, "revl", "proc")


def _usable(directory: str) -> str | None:
    """Why `directory` cannot hold a sidecar, or None; it is made (owner
    only) when missing."""
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        info = os.lstat(directory)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            return f"{directory} is not a directory this user owns"
        if info.st_mode & 0o077:
            os.chmod(directory, 0o700)      # owner only, as recover requires
        if not os.access(directory, os.W_OK | os.X_OK):
            return f"{directory} is not writable"
    except OSError as exc:
        return str(exc)
    return None


def _workspace_root() -> str:
    """The process's file workspace root, or "" when none is set: the root
    `bind_workspace_root` pinned, else `REVL_FS_WORKSPACE`. Read without
    using the workspace, so opening a table never blocks a later binding."""
    try:
        from revl_fs_workspace import WORKSPACE_ENV, pinned_workspace_label
    except ImportError:  # the fs module is not on the path
        return os.environ.get("REVL_FS_WORKSPACE") or ""
    return pinned_workspace_label() or os.environ.get(WORKSPACE_ENV) or ""


def _resolve_existing(path: str) -> str:
    """`path` with every symlink resolved the way the kernel walks it: one
    component at a time from the root, each link's target read and walked in
    its place (a relative target from the link's real parent), `..` taken
    from the real path. A component that does not exist yet, and the rest
    after it, are appended as written, so a state directory not made yet is
    placed where its symlinked parents lead. A chain past 40 links is left
    as written (the kernel refuses it). The ts table uses the same rule."""
    pending = os.path.abspath(path).split(os.sep)
    resolved, hops = os.sep, 0
    while pending:
        name = pending.pop(0)
        if name in ("", "."):
            continue
        if name == "..":
            resolved = os.path.dirname(resolved)
            continue
        candidate = os.path.join(resolved, name)
        try:
            target = os.readlink(candidate)
        except OSError:          # not a link, or not there yet
            target = None
        if target is not None and hops < 40:
            hops += 1
            if os.path.isabs(target):
                resolved = os.sep
            pending[:0] = target.split(os.sep)
            continue
        resolved = candidate
    return resolved


def _inside(path: str, root: str) -> bool:
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


def _contained(directory: str, cwd_under: str) -> str | None:
    """Why the state directory is reachable from where the table's children
    or the program's file capability write, or None. A record there could be
    planted by them, so no record is kept at all. The directory counts as
    inside a root when it is, written (normalised) or resolved, at or under
    that root written or resolved: a state home routed through a link inside
    the root is refused too, since a writer there can repoint the link.
    Checked when the table opens and again before every sidecar write (a
    root bound later)."""
    written = os.path.normpath(os.path.abspath(directory))
    state = _resolve_existing(directory)
    for label, root in (("cwd_under", cwd_under), ("the file workspace root",
                                                   _workspace_root())):
        if not root:
            continue
        roots = {os.path.normpath(os.path.abspath(root)), _resolve_existing(root)}
        for r in sorted(roots):
            for shown in dict.fromkeys((state, written)):
                if _inside(shown, r):
                    return (f"the state directory {shown} is inside {label} {r}, "
                            "where a record could be planted")
    return None


def _say_no_sidecar(why: str) -> None:
    print(f"revl: process sidecar not written ({why}); a crash would leave "
          "this table's children unreported", file=sys.stderr)


def _sidecar_path(cwd_under: str = "") -> tuple[str | None, str]:
    """The table's sidecar file in `state_dir()`, and "" or why there is
    none. None, with one line on stderr, when that directory cannot be used
    or is inside `cwd_under` or the file workspace root: the sidecar is what
    recovery reads after a crash, not a gate, so the row still runs."""
    directory = state_dir()
    why = _contained(directory, cwd_under) or _usable(directory)
    if why is not None:
        _say_no_sidecar(why)
        return None, why
    session = f"{os.getpid()}-{int(time.time() * 1000)}-{next(_SESSIONS)}"
    return os.path.join(directory, session + SIDECAR_SUFFIX), ""


def _write_sidecar(table: "Table") -> None:
    """Rewrite the table's sidecar with the groups it holds now. Called with
    `table.lock` held. A fresh file is renamed over the old one, so a reader
    never sees half of it and nothing planted at the name is written through."""
    if table.sidecar is None:
        return
    why = _contained(os.path.dirname(table.sidecar), table.cwd_under)
    if why is not None:          # a workspace root bound since the open
        _drop_sidecar(table)
        table.sidecar, table.no_sidecar = None, why
        _say_no_sidecar(why)
        return
    groups = [{"pgid": c.pgid, "argv0": c.argv0, "program": c.program,
               "started": c.spawn_window[0], "spawned": c.spawn_window[1]}
              for c in table.children.values()]
    document = {"revl_proc": SIDECAR_VERSION,
                "owner": {"pid": os.getpid(), "opened": table.opened},
                "groups": groups}
    directory = os.path.dirname(table.sidecar)
    try:
        # another table's close may have removed the shared directory
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-", suffix=SIDECAR_SUFFIX)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(document, handle)
            os.replace(tmp, table.sidecar)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    except OSError as exc:
        print(f"revl: process sidecar {table.sidecar} not updated ({exc})",
              file=sys.stderr)


def _drop_sidecar(table: "Table") -> None:
    """A closed table holds no group: its file goes, and the directory with
    it when no other table's file is in there."""
    if table.sidecar is None:
        return
    try:
        os.unlink(table.sidecar)
    except OSError:
        pass
    try:
        os.rmdir(os.path.dirname(table.sidecar))
    except OSError:
        pass


class Table:
    """The row's child table. `allow` and `cwd_under` are the row's config."""

    def __init__(self, allow, cwd_under):
        self.allow = _bounds(allow)
        cwd_under = str(cwd_under or "")
        if cwd_under and not os.path.isabs(cwd_under):
            raise ValueError(f"cwd_under {_q(cwd_under)} is not an absolute path")
        # resolved once, so the check in `_plan` compares resolved paths
        self.cwd_under = os.path.realpath(cwd_under) if cwd_under else ""
        self.children: dict[int, _Child] = {}
        self.next_id = 1
        self.closed = False
        self.spawned = 0                # how many processes this table forked
        self.lock = threading.Lock()
        self.opened = time.time()
        self.sidecar, self.no_sidecar = _sidecar_path(self.cwd_under)

    def spawn(self, cmd: dict) -> _Child:
        """Check, then fork. Raises `_Refused` before any fork."""
        if self.closed:
            raise _Refused("the process table is closed")
        program, argv, cwd, env, timeout_s, merge_err = _plan(self, cmd)
        with self.lock:
            if self.closed:
                raise _Refused("the process table is closed")
            before = time.time()
            try:
                popen = subprocess.Popen(
                    argv,                # a list: never re-parsed by a shell
                    executable=program,
                    shell=False,
                    cwd=cwd,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT if merge_err else subprocess.PIPE,
                    start_new_session=True,
                    close_fds=True,
                )
            except (OSError, ValueError) as exc:
                raise _Refused(f"could not start {_q(argv[0])}: "
                               f"{getattr(exc, 'strerror', None) or exc}") from None
            cid = self.next_id
            self.next_id += 1
            self.spawned += 1
            child = _Child(cid, popen, argv[0], timeout_s)
            child.program = program
            child.spawn_window = (before, time.time())
            self.children[cid] = child
            _write_sidecar(self)
        return child

    def forget(self, child: _Child) -> None:
        with self.lock:
            if self.children.pop(child.id, None) is not None:
                _write_sidecar(self)


def _err(why: str) -> dict:
    return {"ok": False, "why": why, "kind": "", "code": 0, "out": "", "err": "",
            "ms": 0, "child": 0, "done": False}


def _ok(outcome: dict, child: int = 0, done: bool = True) -> dict:
    return {"ok": True, "why": "", "child": child, "done": done, **outcome}


_NOTHING = {"kind": "", "code": 0, "out": "", "err": "", "ms": 0}


def open_table(allow, cwd_under) -> Table:
    return Table(allow, cwd_under)


def close_table(table: Table) -> None:
    """End every child the table started: TERM to each live group, a grace
    period, then KILL. A group with a live member is teardown residue: it is
    recorded (`take_residue`) and written to stderr, then killed. Idempotent."""
    with table.lock:
        if table.closed:
            return
        table.closed = True
        children = list(table.children.values())
    live: list[tuple[_Child, str]] = []
    for child in children:
        child.timer.cancel()
        running = child.popen.poll() is None
        # A reaped leader's group id is probed too. While a member is alive
        # the id stays allocated to this group. Once the group is empty the
        # id is free, and a new group could take it between the probe and the
        # kill; `wait` forgets a finished child whose group is empty, which
        # keeps that window to children nobody waited on.
        if running or _group_alive(child.pgid):
            live.append((child, "running" if running else "reaped"))
            _killpg(child.pgid, _signal.SIGTERM)
            _killpg(child.pgid, _signal.SIGCONT)   # a stopped group must see the TERM
    deadline = time.monotonic() + CLOSE_GRACE_S
    for child, _ in live:
        while time.monotonic() < deadline and (child.popen.poll() is None
                                               or _group_alive(child.pgid)):
            time.sleep(0.01)
        _killpg(child.pgid, _signal.SIGKILL)
    for child in children:
        try:
            child.popen.wait(timeout=CLOSE_GRACE_S)
        except subprocess.TimeoutExpired:
            pass
        child.settle(0.2)
    with table.lock:
        table.children.clear()
        _drop_sidecar(table)
    for child, leader in live:
        record = {"pgid": child.pgid, "argv0": child.argv0, "leader": leader}
        if table.no_sidecar:
            record["no_sidecar"] = table.no_sidecar
        with _RESIDUE_LOCK:
            _RESIDUE.append(record)
        print(f"revl: residue: {residue_line(record)}", file=sys.stderr)


def _run_one(table: Table, cmd: dict) -> dict:
    try:
        child = table.spawn(cmd)
    except _Refused as refused:
        return _err(str(refused))
    if not child.poll_until(child.deadline + CLOSE_GRACE_S):
        child._expire()                         # the timer did not land: force it
        child.poll_until(time.monotonic() + CLOSE_GRACE_S)
    # `run` owns the whole group for its whole life: what the leader left
    # behind is killed before the outcome is returned.
    _killpg(child.pgid, _signal.SIGKILL)
    child.settle(DRAIN_GRACE_S)
    table.forget(child)
    return _ok(child.outcome())


def run_argv(table: Table, cmd: dict) -> dict:
    """Run one command to its end (or its bound) and return the raw outcome."""
    return _run_one(table, cmd)


def run_all(table: Table, cmds: list, at_most) -> list[dict]:
    """Run every command, at most `at_most` at once; results in the order
    asked."""
    cmds = list(cmds or [])
    if not cmds:
        return []
    width = max(1, min(int(at_most or 1), len(cmds)))
    with ThreadPoolExecutor(max_workers=width) as pool:
        return list(pool.map(lambda c: _run_one(table, c), cmds))


def start(table: Table, cmd: dict) -> dict:
    """Start a child and return its id in the table. Its output is drained on
    background threads; `read_out` and `wait` consume it."""
    try:
        child = table.spawn(cmd)
    except _Refused as refused:
        return _err(str(refused))
    return _ok(_NOTHING, child=child.id, done=False)


def _child(table: Table, cid) -> _Child | None:
    with table.lock:
        return table.children.get(int(cid))


def signal(table: Table, cid, sig) -> bool:
    """Send `sig` ("Term", "Kill", "Stop", "Cont") to a started child's whole
    group. False when the id is unknown or nothing of the group is left."""
    child = _child(table, cid)
    number = _SIGNALS.get(str(sig))
    if child is None or number is None:
        return False
    with child.lock:
        if child.popen.poll() is not None and not _group_alive(child.pgid):
            return False
        return _killpg(child.pgid, number)


def wait(table: Table, cid, timeout_ms) -> dict:
    """Wait at most `timeout_ms` for a started child to end. `done` is False
    when it is still running (or the id is unknown, with `why` saying so)."""
    child = _child(table, cid)
    if child is None:
        return _err(f"no child {int(cid)} in this table")
    ms = min(max(0, int(timeout_ms)), MAX_TIMEOUT_MS)
    if not child.poll_until(time.monotonic() + ms / 1000.0):
        return _ok(_NOTHING, child=child.id, done=False)
    child.settle(DRAIN_GRACE_S)
    outcome = child.outcome()
    # A finished child is forgotten, its buffers with it, unless members of
    # its group are still alive: then the close needs it for the residue check.
    if not _group_alive(child.pgid):
        table.forget(child)
    return _ok(outcome, child=child.id, done=True)


def read_out(table: Table, cid, most) -> str:
    """Consume up to `most` bytes of a started child's captured stdout."""
    child = _child(table, cid)
    if child is None:
        return ""
    return child.out.take(int(most))

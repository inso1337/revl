"""Py-tier host support for `stdlib/process.rvl` — start, identify, wait for
and signal a long-running process.

The module's externs are one-line delegations into this file (the stdlib
module is install-origin, so its `@py` bodies may import it ambiently):

  * `start(argv, env, cwd, detached)`: fork one process as an argv list —
    never a shell line — with the given environment as its WHOLE environment
    (nothing is inherited), the given working directory ("" means the revl
    process's own), and, when `detached`, its own session and process group
    (pid == pgid == sid). stdin/stdout/stderr are /dev/null: a started
    process is managed by pid, not by its pipes. The returned handle records
    the pid AND its identity (start time, argv), so a later call can tell
    the pid apart from a reused one.
  * `identity(pid)`: the process's pid, start time (epoch ms), argv and user,
    read from the OS (/proc on Linux; `ps` + `sysctl kern.procargs2` elsewhere).
  * `alive(proc)`: whether the pid is still the same process.
  * `wait(proc, timeout_ms)`: at most `timeout_ms` for a process this runtime
    started; the exit status when it ended, `done` false when the bound ran
    out first.
  * `signal(proc, sig, group)`: refuse (kind "reused") when the pid now
    belongs to a different process; send the signal to the process, or to
    its whole group when `group` is true and the child is a group leader.

Every answer carries `ok` and, on refusal, a `kind` — "spawn", "badarg",
"gone", "reused", "denied" — plus a `why` sentence; stdlib/process.rvl maps
the kind onto its named `ProcError` cases.

The ts peer is backends/typescript/revl_process_ts.ts: the same rules, the
same kinds and the same sentences.
"""

from __future__ import annotations

import os
import pwd
import shutil
import signal as _signal
import subprocess
import threading
import time

# Children this runtime started, pid -> Popen. `wait` reaps from here; a
# handle whose pid is not here is still checked against the OS identity.
_CHILDREN: dict[int, subprocess.Popen] = {}
_LOCK = threading.Lock()

_SIGNALS = {
    "Term": _signal.SIGTERM,
    "Kill": _signal.SIGKILL,
    "Int": _signal.SIGINT,
    "Hup": _signal.SIGHUP,
    "Stop": _signal.SIGSTOP,
    "Cont": _signal.SIGCONT,
}

_HAS_PROC = os.path.isdir("/proc")
_CLK_TCK = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


# ------------------------------------------------------------------ identity

def _boot_time_s() -> int:
    try:
        with open("/proc/stat", "r", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("btime "):
                    return int(line.split()[1])
    except OSError:
        pass
    return 0


def _linux_identity(pid: int):
    """(start_ms, argv, user) from /proc, or None when there is no such pid."""
    try:
        with open(f"/proc/{pid}/stat", "r", encoding="ascii", errors="replace") as fh:
            stat = fh.read()
    except OSError:
        return None
    # comm may hold spaces and parens: the fields start after the last ')'
    tail = stat[stat.rfind(")") + 1:].split()
    # tail[0] is state; starttime is field 22 overall => tail index 19
    try:
        starttime = int(tail[19])
    except (IndexError, ValueError):
        return None
    start_ms = (_boot_time_s() + starttime // _CLK_TCK) * 1000 \
        + (starttime % _CLK_TCK) * 1000 // _CLK_TCK
    argv: list[str] = []
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as fh:
            raw = fh.read()
        argv = [part.decode("utf-8", "replace")
                for part in raw.split(b"\0") if part != b""]
    except OSError:
        pass
    user = ""
    try:
        with open(f"/proc/{pid}/status", "r", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("Uid:"):
                    uid = int(line.split()[1])
                    try:
                        user = pwd.getpwuid(uid).pw_name
                    except KeyError:
                        user = str(uid)
                    break
    except OSError:
        pass
    return start_ms, argv, user


_MONTHS = {m: i + 1 for i, m in enumerate(
    ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
     "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"])}


# ------------------------------------------------------------- macOS via ctypes
# No subprocess is spawned here (a confined runtime may deny `ps`/`sysctl`
# binaries): the start time and uid come from libproc's proc_pidinfo and the
# argv from the sysctl(3) KERN_PROCARGS2 call, both plain function calls.

_LIBC = None
_LIBPROC = None


def _libc():
    global _LIBC
    if _LIBC is None:
        import ctypes
        import ctypes.util
        _LIBC = ctypes.CDLL(ctypes.util.find_library("c") or "libc.dylib",
                            use_errno=True)
    return _LIBC


def _libproc():
    global _LIBPROC
    if _LIBPROC is None:
        import ctypes
        try:
            _LIBPROC = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        except OSError:
            _LIBPROC = False
    return _LIBPROC or None


def _mac_bsdinfo(pid: int):
    """(start_ms, uid) from proc_pidinfo(PROC_PIDTBSDINFO), or None. The
    start timeval is located by a plausibility scan, so a layout change in
    the struct cannot silently read another field."""
    libproc = _libproc()
    if libproc is None:
        return None
    import ctypes
    import struct
    import time
    buf = ctypes.create_string_buffer(4096)
    n = libproc.proc_pidinfo(pid, 3, 0, buf, 4096)     # 3 = PROC_PIDTBSDINFO
    if n <= 0:
        return None
    raw = buf.raw[:n]
    now = time.time()
    start_ms = None
    for off in range(0, max(0, n - 15), 4):
        sec, usec = struct.unpack_from("<qq", raw, off)
        if 0 < now - sec < 86400 and 0 <= usec < 1000000:
            start_ms = int(sec * 1000 + usec // 1000)
            break
    if start_ms is None:
        return None
    uid = struct.unpack_from("<I", raw, 20)[0] if n >= 24 else 0
    return start_ms, uid


def _mac_argv(pid: int) -> list[str]:
    """The exact argv from sysctl(3) KERN_PROCARGS2: an int32 argc, then the
    NUL-terminated executable path, then the NUL-terminated arguments."""
    import ctypes
    import struct
    libc = _libc()
    mib = (ctypes.c_int * 3)(1, 49, pid)               # CTL_KERN, KERN_PROCARGS2
    size = ctypes.c_size_t(0)
    if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or size.value <= 4:
        return []
    buf = ctypes.create_string_buffer(size.value)
    if libc.sysctl(mib, 3, buf, ctypes.byref(size), None, 0) != 0:
        return []
    raw = buf.raw[:size.value]
    try:
        argc = struct.unpack_from("<i", raw, 0)[0]
    except struct.error:
        return []
    parts = raw[4:].split(b"\0")
    # parts[0] is the exec path, then alignment padding (empty strings), then
    # the argc arguments
    argv = [p for p in parts[1:] if p != b""][:argc]
    return [p.decode("utf-8", "replace") for p in argv]


def _mac_user(uid: int) -> str:
    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _mac_identity(pid: int):
    got = _mac_bsdinfo(pid)
    if got is None:
        return None
    start_ms, uid = got
    return start_ms, _mac_argv(pid), _mac_user(uid)


# ------------------------------------------------------------- ps as a fallback

def _ps_lstart_ms(pid: int):
    """`ps -o lstart= -p PID` as epoch ms, or None. The C-locale ctime form
    ("Mon Jan  2 15:04:05 2006") parsed by hand — no locale dependence."""
    try:
        out = subprocess.run(["ps", "-o", "lstart=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    text = out.stdout.strip()
    if out.returncode != 0 or not text:
        return None
    parts = text.split()
    if len(parts) != 5 or parts[1] not in _MONTHS:
        return None
    import calendar
    try:
        hh, mm, ss = (int(x) for x in parts[3].split(":"))
        return int(calendar.timegm(
            (int(parts[4]), _MONTHS[parts[1]], int(parts[2]), hh, mm, ss,
             0, 0, 0))) * 1000
    except ValueError:
        return None


def _ps_user(pid: int) -> str:
    try:
        out = subprocess.run(["ps", "-o", "user=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0:
            return out.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        pass
    return ""


def _ps_argv(pid: int) -> list[str]:
    try:
        out = subprocess.run(["ps", "-o", "args=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=10)
        if out.returncode == 0 and out.stdout.strip():
            return out.stdout.strip().split(" ")
    except (OSError, subprocess.TimeoutExpired):
        pass
    return []


def _read_identity(pid: int):
    """(start_ms, argv, user) for a live pid, or None when there is none.
    A zombie still answers (its start time is what tells a reused pid apart);
    its argv may be empty, which the caller treats as "unknown"."""
    if _HAS_PROC:
        return _linux_identity(pid)
    got = _mac_identity(pid)
    if got is not None:
        return got
    start_ms = _ps_lstart_ms(pid)
    if start_ms is None:
        return None
    return start_ms, _ps_argv(pid), _ps_user(pid)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


# ------------------------------------------------------------------ the checks

def _refused(kind: str, why: str) -> dict:
    return {"ok": False, "kind": kind, "why": why, "pid": 0, "start_ms": 0,
            "argv": [], "user": "", "detached": False, "done": False,
            "status": "", "code": 0, "sent": False}


def _done_false(pid: int) -> dict:
    return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": 0,
            "argv": [], "user": "", "detached": False, "done": False,
            "status": "", "code": 0, "sent": False}


class _BadArg(Exception):
    """A malformed argument: refused before anything is forked."""


class _NoProgram(Exception):
    """argv[0] resolves to no executable."""


def _program(argv0: str) -> str:
    """The file to execute for argv[0]. A bare name is looked up now, on the
    PATH of the revl process, never on a PATH the child's own environment
    would supply: the environment cannot swap in another program."""
    if "/" in argv0:
        return argv0
    found = shutil.which(argv0, path=os.environ.get("PATH", os.defpath))
    if found is None:
        raise _NoProgram(f"argv[0] {argv0!r} is not found on the PATH of the revl process")
    return found


def _plan(argv, env, cwd: str, detached: bool):
    """Validate one start. Raises _BadArg / _NoProgram with the sentence."""
    argv = [str(a) for a in (argv or [])]
    if not argv or not argv[0]:
        raise _BadArg("argv is empty: name the program as argv[0]")
    if any("\0" in a for a in argv):
        raise _BadArg("an argv item holds a NUL byte")
    pairs = env.items() if hasattr(env, "items") else (env or [])
    clean: dict[str, str] = {}
    for key, value in pairs:
        key, value = str(key), str(value)
        if not key or "=" in key or "\0" in key or "\0" in value:
            raise _BadArg(f"env key {key!r} is not a variable name")
        clean[key] = value
    cwd = str(cwd or "")
    return _program(argv[0]), argv, (cwd or None), clean, bool(detached)


def _same(recorded_start_ms: int, recorded_argv, start_ms: int, argv) -> bool:
    """Whether the pid's current identity is the recorded one. The start time
    is the discriminator; the argv is compared too whenever the OS still
    reports it (a zombie's argv reads empty and is not compared)."""
    if int(start_ms) != int(recorded_start_ms):
        return False
    if argv and list(argv) != [str(a) for a in recorded_argv]:
        return False
    return True


def _check_handle(proc) -> tuple:
    """(pid, start_ms, argv) of a handle record, refusing a reused or gone
    pid. Returns (None, kind, why) on refusal."""
    pid = int(proc.get("pid") or 0)
    start_ms = int(proc.get("start_ms") or 0)
    argv = [str(a) for a in (proc.get("argv") or [])]
    with _LOCK:
        popen = _CHILDREN.get(pid)
    if not _pid_alive(pid):
        # ended; a handle we hold is still valid (wait reports its status,
        # signal finds nothing left, alive is false)
        if popen is not None:
            return pid, start_ms, argv
        return None, "gone", f"no process {pid} is running"
    got = _read_identity(pid)
    if got is None:
        # alive but unreadable (a zombie on a host without readable proc
        # info): only our own still-running child may be claimed
        if popen is not None and popen.poll() is None:
            return pid, start_ms, argv
        return None, "gone", f"no process {pid} is running"
    cur_start, cur_argv, _user = got
    if not _same(start_ms, argv, cur_start, cur_argv):
        return None, "reused", (
            f"pid {pid} now belongs to a different process: its start time "
            "or command line no longer matches the record")
    return pid, start_ms, argv


# ------------------------------------------------------------------ the externs

def start(argv, env, cwd, detached) -> dict:
    """Start one process and return its handle: pid plus the identity read
    back from the OS right after the fork (before any reap)."""
    try:
        program, argv, cwd_arg, clean_env, detached = _plan(argv, env, cwd, detached)
    except _BadArg as exc:
        return _refused("badarg", str(exc))
    except _NoProgram as exc:
        return _refused("spawn", str(exc))
    try:
        popen = subprocess.Popen(
            argv,                 # a list: never re-parsed by a shell
            executable=program,
            shell=False,
            cwd=cwd_arg,          # None: the revl process's own working directory
            env=clean_env,        # the child's WHOLE environment: nothing inherited
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=detached,
            close_fds=True,
        )
    except (OSError, ValueError) as exc:
        return _refused("spawn", f"could not start {argv[0]!r}: "
                        f"{getattr(exc, 'strerror', None) or exc}")
    pid = popen.pid
    got = _read_identity(pid)
    if got is not None:
        start_ms = int(got[0])
    else:
        start_ms = int(time.time() * 1000)
    with _LOCK:
        _CHILDREN[pid] = popen
    return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": start_ms,
            "argv": argv, "user": "", "detached": detached, "done": False,
            "status": "", "code": 0, "sent": False}


def identity(pid) -> dict:
    """The process's pid, start time (epoch ms), argv and user — Err "gone"
    when no such process is running."""
    pid = int(pid)
    got = _read_identity(pid)
    if got is None and not _pid_alive(pid):
        return _refused("gone", f"no process {pid} is running")
    if got is None:
        # alive but unreadable (a zombie on a /proc-less host): start time is
        # unknown, so the handle cannot claim it
        return _refused("gone", f"process {pid} is running but its identity cannot be read")
    start_ms, argv, user = got
    return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": int(start_ms),
            "argv": argv, "user": user, "detached": False, "done": False,
            "status": "", "code": 0, "sent": False}


def alive(proc) -> bool:
    """Whether the handle's pid is still that same process."""
    checked = _check_handle(proc)
    if checked[0] is None:
        return False
    pid = checked[0]
    with _LOCK:
        popen = _CHILDREN.get(pid)
    if popen is not None:
        return popen.poll() is None
    return _pid_alive(pid)


def wait(proc, timeout_ms) -> dict:
    """Wait at most `timeout_ms` for a started process to end. `done` false:
    still running at the bound. Only a process this runtime started has a
    knowable exit status."""
    pid = int(proc.get("pid") or 0)
    with _LOCK:
        popen = _CHILDREN.get(pid)
    if popen is not None:
        # ours: the child's own exit status is knowable, reaped or not
        try:
            rc = popen.wait(timeout=max(0, int(timeout_ms)) / 1000.0)
        except subprocess.TimeoutExpired:
            return _done_false(pid)
        if rc is not None and rc < 0:
            status, code = "signaled", -rc
        else:
            status, code = "exited", int(rc or 0)
        return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": 0,
                "argv": [], "user": "", "detached": False, "done": True,
                "status": status, "code": code, "sent": False}
    checked = _check_handle(proc)
    if checked[0] is None:
        return _refused(checked[1], checked[2])
    pid = checked[0]
    # not ours: poll liveness; if it ends during the bound we cannot know
    # how, and say so rather than invent a status
    deadline = time.monotonic() + max(0, int(timeout_ms)) / 1000.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return _refused("gone", f"process {pid} ended and was not started "
                            "by this runtime, so its exit status is unknown")
        time.sleep(0.01)
    if not _pid_alive(pid):
        return _refused("gone", f"process {pid} ended and was not started "
                        "by this runtime, so its exit status is unknown")
    return _done_false(pid)


def signal(proc, sig, group: bool) -> dict:
    """Send `sig` to the handle's process — or its whole group when `group`
    is true and the child is a group leader. A reused pid is refused."""
    checked = _check_handle(proc)
    if checked[0] is None:
        return _refused(checked[1], checked[2])
    pid = checked[0]
    number = _SIGNALS.get(str(sig))
    if number is None:
        return _refused("badarg", f"unknown signal {sig!r}")
    if group:
        if not proc.get("detached"):
            return _refused("badarg", f"pid {pid} is not a process-group leader: "
                            "start it detached to signal its group")
        target = -pid
    else:
        target = pid
    try:
        os.kill(target, number)
        return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": 0,
                "argv": [], "user": "", "detached": False, "done": False,
                "status": "", "code": 0, "sent": True}
    except ProcessLookupError:
        return {"ok": True, "kind": "", "why": "", "pid": pid, "start_ms": 0,
                "argv": [], "user": "", "detached": False, "done": False,
                "status": "", "code": 0, "sent": False}
    except PermissionError:
        return _refused("denied", f"not permitted to signal pid {pid}")

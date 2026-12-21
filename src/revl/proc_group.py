"""Start a child as the root of a process tree that can be stopped as a whole.

One rule for every site that has to end a child and what it started (#3973,
#4031). POSIX: the child gets its own session, so its pid is the group id, and
the group gets SIGTERM or SIGKILL through `os.killpg`. Windows has no sessions
and no `os.killpg`: the child gets a new process group and the tree is ended
with `taskkill /T`, plus `/F` when forced.
"""

from __future__ import annotations

import os
import signal
import subprocess


def group_spawn_kwargs() -> dict:
    """Popen kwargs that make the child the root of a group that can be stopped."""
    if hasattr(os, "killpg"):
        return {"start_new_session": True}
    return {"creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)}


def signal_group(process: subprocess.Popen, force: bool) -> None:
    """End the child's process tree: SIGTERM or SIGKILL to the POSIX group,
    `taskkill /T` (plus `/F` when forced) to the tree on Windows. Raises
    OSError when it cannot signal; the caller falls back to the child alone."""
    if hasattr(os, "killpg"):
        os.killpg(process.pid, signal.SIGKILL if force else signal.SIGTERM)
        return
    command = ["taskkill", "/T", "/PID", str(process.pid)]
    if force:
        command.insert(1, "/F")
    done = subprocess.run(command, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, check=False, text=True,
                          encoding="utf-8", errors="surrogateescape")
    if force and done.returncode != 0:
        # e.g. access denied: let the caller end the leader directly so a
        # final wait cannot block on a child taskkill left alive.
        raise OSError(f"taskkill /F /T exited {done.returncode}")

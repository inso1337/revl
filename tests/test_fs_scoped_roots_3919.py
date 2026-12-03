"""Scoped workspace roots (issue #3919): the fs write guard's root can be
narrowed to a scope smaller than the process — a session or fiber — so two
sessions under one process root are confined apart by revl itself.

The process root is still `REVL_FS_WORKSPACE` (unchanged behaviour); the new
piece is `revl_fs_workspace.narrow_workspace_root`, which binds a narrower
root to the current scope (a ContextVar, so a fiber/task the scope starts
inherits it), validates it against the root already in force — never wider
than the process root, refused BY NAME when it would widen — and, while
active, makes `workspace_root()` return the narrowed root so the whole jail
(named endpoints, sidecars, inverse sources, the syscall-time walk) confines
to it. A process-wide registry of ACTIVE scoped roots lets a refusal name
the sibling session root that contains the refused target.

The acceptance scenario: two sessions with SIBLING roots under one process
root. Session A's witnessed `write` (the real `stdlib/fs.rvl` `@py` body,
driven through the emitted module like tests/test_fs_confinement_escapes.py)
into session B's root is refused by the guard itself, with the refusal
naming both roots. Every test here fails on the base revision, where
`narrow_workspace_root` does not exist and one root per process is all the
guard has.
"""

from __future__ import annotations

import asyncio
import copy
import os
import sys
import types
from pathlib import Path

import pytest

from revl.compiler import compile_files

_ROOT = Path(__file__).resolve().parents[1]
_BACKEND = _ROOT / "backends" / "python"
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))
import revl_fs_workspace as ws  # noqa: E402

_BASE = compile_files([str(_ROOT / "stdlib" / "fs.rvl")])


def _component() -> dict:
    return {"name": "Probe", "source": "fs.rvl", "config": [],
            "requires": {}, "provides": {}, "body": []}


def _fs_module():
    """The emitted py module for stdlib/fs.rvl, so the real `write` `@py`
    body can be driven directly (the shape tests/test_fs_stdlib.py and
    tests/test_fs_confinement_escapes.py use)."""
    from revl._paths import python_backend_emitter  # noqa: PLC0415
    emit = python_backend_emitter()
    ir = copy.deepcopy(_BASE)
    ir["components"] = [_component()]
    module = types.ModuleType("fs_scoped_mod")
    sys.modules["fs_scoped_mod"] = module
    exec(compile(emit.emit(ir), "fs_scoped_mod.py", "exec"), module.__dict__)
    return module


@pytest.fixture
def sessions(tmp_path, monkeypatch):
    """One process root with two SIBLING session roots under it, the way a
    host runs two agent sessions (a worktree per ticket) in one process."""
    proc = tmp_path / "proc"
    root_a = proc / "sessionA"
    root_b = proc / "sessionB"
    for d in (proc, root_a, root_b):
        d.mkdir()
    (root_b / "secret.txt").write_text("session B's bytes\n", encoding="utf-8")
    monkeypatch.setenv(ws.WORKSPACE_ENV, str(proc))
    return proc, root_a, root_b


def _real(p: Path) -> str:
    return os.path.realpath(str(p))


def test_process_root_behaviour_is_unchanged(sessions):
    """No scope active: the guard still allows the whole process root, so a
    write into session B's directory is admitted when no session has
    narrowed. The process-level root is not narrowed by this change."""
    proc, root_a, root_b = sessions
    mod = _fs_module()
    result = mod.write(str(root_b / "from_process_root.txt"), "broad write")
    assert isinstance(result, mod.Ok), result
    assert (root_b / "from_process_root.txt").read_text(encoding="utf-8") == "broad write"
    assert ws.workspace_root() == _real(proc)


def test_session_a_write_into_session_b_root_is_refused_naming_both_roots(sessions):
    """THE ACCEPTANCE: both sessions active under one process root; a write
    by session A into B's root is refused by the guard itself, and the
    refusal names both roots."""
    proc, root_a, root_b = sessions
    mod = _fs_module()
    real_a, real_b = _real(root_a), _real(root_b)

    async def run():
        b_entered = asyncio.Event()

        async def session_b():
            with ws.narrow_workspace_root(str(root_b)):
                b_entered.set()
                await asyncio.sleep(0.5)  # stay active while session A writes

        task_b = asyncio.create_task(session_b())
        # bounded wait: on a revision without scoped roots the session-B task
        # raises immediately, the event never sets, and this times out — a
        # clean failure, not a hang
        await asyncio.wait_for(b_entered.wait(), timeout=10)
        try:
            with ws.narrow_workspace_root(str(root_a)):
                assert ws.workspace_root() == real_a
                result = mod.write(str(root_b / "secret.txt"), "ATTACKER BYTES")
        finally:
            await task_b
        return result

    result = asyncio.run(run())
    assert isinstance(result, mod.Err), "the guard itself must refuse the cross-session write"
    err = result.value
    assert err["code"] == "EOUTSIDE"
    assert real_a in err["message"], f"refusal must name session A's root: {err['message']}"
    assert real_b in err["message"], f"refusal must name session B's root: {err['message']}"
    # B's file is untouched
    assert (root_b / "secret.txt").read_text(encoding="utf-8") == "session B's bytes\n"


def test_scope_is_inherited_by_what_it_starts(sessions):
    """A fiber/task the scope starts inherits the narrowed root: a write
    launched inside a child task of session A into B's root is refused the
    same way, and a write into A's own root from the child succeeds."""
    proc, root_a, root_b = sessions
    mod = _fs_module()
    real_a, real_b = _real(root_a), _real(root_b)

    async def run():
        b_entered = asyncio.Event()

        async def session_b():
            with ws.narrow_workspace_root(str(root_b)):
                b_entered.set()
                await asyncio.sleep(0.5)

        task_b = asyncio.create_task(session_b())
        await asyncio.wait_for(b_entered.wait(), timeout=10)
        try:
            with ws.narrow_workspace_root(str(root_a)):
                async def child():
                    assert ws.workspace_root() == real_a, \
                        "the child task must inherit the narrowed root"
                    refused = mod.write(str(root_b / "secret.txt"), "X")
                    allowed = mod.write("own.txt", "mine")
                    return refused, allowed
                refused, allowed = await asyncio.create_task(child())
        finally:
            await task_b
        return refused, allowed

    refused, allowed = asyncio.run(run())
    assert isinstance(refused, mod.Err) and refused.value["code"] == "EOUTSIDE"
    assert real_a in refused.value["message"] and real_b in refused.value["message"]
    assert isinstance(allowed, mod.Ok)
    assert (root_a / "own.txt").read_text(encoding="utf-8") == "mine"
    assert (root_b / "secret.txt").read_text(encoding="utf-8") == "session B's bytes\n"


def test_narrowing_never_wider_than_the_process_root_is_refused_by_name(sessions, tmp_path):
    """A scope root outside the root in force — here the tmp dir ABOVE the
    process root — is refused by name, naming both the attempted root and
    the root in force. The process root is the ceiling."""
    proc, root_a, root_b = sessions
    outside = tmp_path  # the parent of proc: wider than the process root

    with pytest.raises(ws.ConfinementError) as ei:
        with ws.narrow_workspace_root(str(outside)):
            pass
    assert ei.value.code == "ESCOPE"
    assert _real(outside) in ei.value.message
    assert _real(proc) in ei.value.message

    # and from inside a session scope, widening back out is refused too
    with ws.narrow_workspace_root(str(root_a)):
        with pytest.raises(ws.ConfinementError) as ei2:
            with ws.narrow_workspace_root(str(proc)):
                pass
        assert ei2.value.code == "ESCOPE"
        assert _real(proc) in ei2.value.message and _real(root_a) in ei2.value.message


def test_nested_narrowing_confines_further(sessions):
    """A scope may narrow INSIDE its own root: a sub-scope of session A is
    refused paths in the rest of A, and the refusal names the sub-root."""
    proc, root_a, root_b = sessions
    sub = root_a / "sub"
    sub.mkdir()
    real_sub = _real(sub)
    with ws.narrow_workspace_root(str(root_a)):
        with ws.narrow_workspace_root(str(sub)):
            assert ws.workspace_root() == real_sub
            with pytest.raises(ws.ConfinementError) as ei:
                ws.resolve_within(str(root_a / "other.txt"))
            assert ei.value.code == "EOUTSIDE"
            assert real_sub in ei.value.message
        assert ws.workspace_root() == _real(root_a)
    assert ws.workspace_root() == _real(proc)
    assert ws.scoped_workspace_root() is None


def test_scoped_root_via_public_revl_api(sessions):
    """The host API is exported through `revl.fs_workspace` (the supported,
    separately versioned surface), not only through the backend module."""
    from revl import fs_workspace
    proc, root_a, root_b = sessions
    assert fs_workspace.SCOPED_ROOT_API_VERSION == 1
    with fs_workspace.narrow_workspace_root(str(root_a)):
        assert fs_workspace.scoped_workspace_root() == _real(root_a)
        assert ws.workspace_root() == _real(root_a)
    assert fs_workspace.scoped_workspace_root() is None

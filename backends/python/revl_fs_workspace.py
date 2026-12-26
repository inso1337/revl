"""Session workspace-root confinement for the witnessed `stdlib/fs.rvl` externs
(roadmap item 244, the confinement slice; docs/witnessed-fs.md).

This is the py-tier support module the `@py` extern bodies in `stdlib/fs.rvl`
import. The emitted module runs with `backends/python` on `sys.path`
(`src/revl/mcp/session.py`, `backends/python/loader.py`), so an `@py` body can
`import revl_fs_workspace` and reach these helpers. Other tiers get their own
confinement support when Slice 2b lands their fs bodies; this file is py-only.

# Why confinement lives here, not in the language

A witnessed fs effect is auto-approved (item 246) and discharged silently at
commit (item 245). Without a workspace boundary, an agent holding `fs`
authority could witnessed-mutate anywhere the process can reach, permanently,
invisible to the single commit prompt. The guard makes the reversible-effect
story honest: every witnessed write/rm/move/mkdir is refused unless its target
resolves inside one configured session root, and the reversal machinery itself
(the garbage dir, the preimage snapshots) also lives inside that root, so
undoing a mutation can never escape confinement either.

# The four path families (the choke point, stated as an enumeration)

An earlier revision of this file claimed `resolve_within` was "the single choke
point every forward op AND every inverse routes through". It was not: three
families of paths reached a syscall without passing through it, and an
adversarial audit turned each into an executed escape. The claim is now
maintained as an EXPLICIT enumeration — `PATH_FAMILIES` below — with one guard
entry point per family, and `tests/test_fs_confinement_families.py` scans the
`@py` bodies of `stdlib/fs.rvl` to prove no path reaches a mutating syscall by
any other route. A fifth family cannot be added silently: the scan refuses a
raw `os.*` mutation in a body, and the family table has to be edited (and the
test with it) to admit a new one.

1. `named-endpoint` (`resolve_within`) — a path an op was HANDED: `write`'s
   target, `rm`'s target, `move`'s two endpoints, `mkdir`'s target, and every
   inverse's target. Realpathed (must #1: symlinks resolved BEFORE the
   membership test) and refused unless it lands inside the root.
2. `sidecar-directory` (`garbage_dir`, `preimage_dir`, `fresh_sidecar`) — the
   reversal machinery's OWN directories and the files made inside them (must
   #3). Previously built with `os.path.join` + `os.makedirs(exist_ok=True)` and
   returned unresolved; `makedirs`' existence check follows symlinks, so a
   pre-existing `.revl-fs-garbage` / `.revl-fs-preimage` symlink inside the
   workspace silently redirected every preimage snapshot and every parked `rm`
   OUT of the root. Now the directory is created through a directory fd on the
   root, `lstat`-checked to be a real directory and not a link, and returned
   only after `resolve_within` confirms it.
3. `inverse-source` (`resolve_sidecar`) — an inverse's SOURCE endpoint:
   `restore`'s `preimage`, `unrm`'s `garbage`. Previously unchecked, and
   `os.replace` is a RENAME, so an unchecked source is a steal-and-destroy
   primitive: a witness naming a file outside the root removed it from where it
   lived and planted it inside the workspace. `resolve_sidecar` confines the
   source AND requires it to sit inside the matching sidecar directory, so an
   inverse can consume only a sidecar this workspace itself produced — never an
   arbitrary path, inside the root or out (see "why the inverses are `acquire`").
4. `syscall-time` (`open_confined_write`, `replace_confined`, `remove_confined`,
   `mkdir_confined`, `rmdir_confined`, `snapshot_preimage`, `write_through`,
   `confirm_landed`), the mutation itself. Resolving a path and then
   re-walking it BY NAME at the syscall leaves a check-to-syscall window;
   measured on the previous revision, a competing thread in the workspace won
   it on essentially every trial. Every mutation now runs through a directory
   fd walked down from the workspace root one component at a time with
   `O_NOFOLLOW`, so no component can be swapped for a symlink after the check:
   the syscall reaches the inode the check admitted, or it fails. This family
   is also where the HARDLINK control lives (below) and where a write's
   truthfulness is established (`confirm_landed`, "a write never lies" below).

# Every guard entry point is TOTAL (roadmap 422 F6)

A `@py` body in `stdlib/fs.rvl` catches `FsOpError` and turns it into
`Err(FsError)`. Anything else escapes the body as a raw exception, which breaks
the module's stated Fallible contract: `write` is declared
`-> Result[WriteWitness, FsError]` and a caller that handles the `Err` arm still
crashes. Executed instance: a NUL byte in a path made `os.path.realpath` raise
`ValueError("embedded null character")` straight out of all four witnessed ops.
`hostfile.py:189-196` already handles exactly this for the item-396 jail; the
workspace guard had not had the same treatment.

The fix is structural rather than one `except` per call site: `_make_total`
wraps EVERY entry point named in `PATH_FAMILIES` and `READ_HELPERS`, so an
`OSError` or a `ValueError` escaping any of them becomes an `FsOpError` carrying
a code, a sentence and the offending path. The enumeration is what decides,
which means a fifth entry point added to the table is total the moment it is
listed, and `tests/test_fs_confinement_families.py` asserts the wrapping over
the same table. Private helpers (`_open_dirfd`, `_split`, ...) are NOT wrapped:
they are internal, their callers translate their errnos deliberately, and the
totality claim is about the surface a body can reach.

# A write never lies (roadmap 431(b))

`open_confined_write` holds an fd, so a competing writer that unlinks the leaf
between the open and the write does not divert the bytes, they go to the inode
the check admitted, which by then is an ORPHAN with no directory entry. The
write then reported `Ok` with a witness naming a path that does not hold those
bytes: the discharge descriptor enumerated a successful witnessed write, the
file was gone, and the undo would "restore" a preimage over a forward mutation
that never became visible. Confinement held throughout; the RESULT was false.

The answer is not to recreate the vanished leaf. "Atomic against a concurrent
unlink" is a liveness promise this jail cannot honour, the premise is that the
workspace writer is untrusted, so whatever a create-or-replace put back can be
unlinked again the instant after, and a rename-based write would additionally
have to reintroduce the by-name step the directory-fd walk exists to remove.
What the reversibility story actually needs is that the witness be TRUE. So
`confirm_landed` re-walks to the parent through the same directory fds and
compares `(st_dev, st_ino)` on the leaf against the fd that was written: if the
name no longer resolves to the written inode, the write is an `Err(ERACE)`, not
an `Ok`. An `Err` registers no inverse, `discard_write` removes the preimage
sidecar and (only when the leaf is still OUR inode) the file the open created,
so a lost race leaves no residue and no witness at all.

# Hardlinks

`realpath` cannot see through a hardlink: an inside name and an outside name
can be two directory entries for the SAME inode, and every path-based check
passes while a write mutates the file outside the root. Worse, the undo's
`os.replace(preimage, target)` replaces the NAME and breaks the link, so the
inside file reads as reverted while the outside file keeps the attacker's
bytes — residue no discharge descriptor enumerates.

Writing through an fd does not fix this (the fd names the same shared inode),
so the honest control is REFUSAL: `open_confined_write` `fstat`s the fd it
opened and returns `EMULTILINK` when `st_nlink > 1`. A refused write is an
`Err`, so Ok-conditional registration means nothing is registered and there is
no undo to mislead. The cost is real and stated plainly: a legitimately
hardlinked file inside the workspace cannot be witnessed-written. That is the
right trade here — the workspace jail's whole premise is that the workspace
writer is untrusted, unlike `hostfile.py`'s item-396 jail, where an accepted
hardlink residual is justified by the author already controlling the bytes.

# Why the inverses are `acquire`, not `pure` (and what makes that safe)

The `restore`/`unrm`/`unmove`/`rmdir_if_empty` externs MUTATE the filesystem —
they unlink or rename real files — so they are `acquire`, not `pure`. `pure`
would be a false statement of effect: a `pure` extern carries no effect in the
G8 audit and is callable from every pure position, so a plain `fn` could unlink
or rename a confined file with no effect-gate crossing at all. `acquire` states
the effect honestly. The classification choice is constrained:
`_check_witnessed_inverse` (src/revl/lower.py, item 243 rule 3, G5) requires a
witnessed extern's declared inverse to be non-emitting and non-witnessed — an
emitting inverse crosses a one-way boundary during teardown, a witnessed one is
infinite regress — which leaves `pure` and `acquire`; the parser refuses a
`[caps]` bracket on both (only `witnessed[...]`/`emission[...]` are
capability-scoped). Of those two, only `acquire` reports the mutation. It has no
capability token, but it IS effect-position-bound: a bare call to an `acquire`
inverse from a plain `fn`/`test` body is refused (G4,
`_refuse_effect_position_bound_externs_in_fn_body`). `acquire` mandates an
`undo`; the reversal is terminal (nothing left to release once the world is
back), so each names the `settled` no-op as its own teardown.

Two things bound the residual authority. First, the effect gate above: the
inverse cannot be invoked as a free pure primitive. Second, the shrunken reach:
the inverses' entire authority is to move a sidecar THIS WORKSPACE PRODUCED back
over a path inside the same workspace, or delete a path inside the workspace.
Every endpoint, source and target, is confined; the source is additionally
restricted to the sidecar directories. So the WAL-replay vector (`revl recover`
reconstructing an inverse from a forged witness, src/revl/recovery.py) hits the
same guard with no revl source involved. What remains is bounded by the jail
itself, which is exactly the property the jail is supposed to provide.

# Host capability: a host without the dir-fd walk refuses EARLY (issue #1946)

The walk above is not an optimisation, it IS the confinement, so a host whose
`os` cannot perform it cannot honestly host a witnessed fs mutation. Windows is
that host: `os.supports_dir_fd` is empty, `O_DIRECTORY`/`O_NOFOLLOW` do not
exist, and a directory cannot be opened as a descriptor. The pinned binder
(`bind_workspace_root`) has always refused such a host with `ENOTSUP`; the
DEFAULT unpinned path had no such check, so `_open_dirfd`'s `os.open(dir)`
returned `EACCES`, and the generic `OSError` branch in `open_confined_write`
reported that as `EOUTSIDE` — "the path to the write target changed under the
confinement check". Nothing had raced: the platform cannot open a directory at
all, and the message named a lost race that never happened.

`dirfd_walk_supported()` is now the one predicate both paths share, and
`_root_dirfd` — the descriptor every mutation needs before its first syscall —
refuses with `ENOTSUP` when it is false. So `write`/`rm`/`mkdir`/`move` all fail
before any partial work, with a message that names the platform limitation, and
the pure observations (`resolve_within`, `lexists`, `is_dir`) keep working.
Request (2) of the issue — a real Windows implementation built on `CreateFileW`
with `FILE_FLAG_OPEN_REPARSE_POINT` plus `GetFinalPathNameByHandleW` — is
deliberately NOT attempted here; the refusal is what makes a Windows caller's
failure legible meanwhile.

# Configuring the root

The session workspace root is read from the `REVL_FS_WORKSPACE` environment
variable (py tier). Keeping it in the process environment — rather than
threading it through component config — matches the toy witnessed fixture
(`tests/test_witnessed_runtime.py`, `REVL_WIT_TARGET`) and keeps the `@py`
bodies a pure host-local read with no cordis config-resolution dependency.
A future tier / item 294 (parameterized capabilities) can promote this to a
typed session capability; for the py H1 slice it is one env var.

That env var is the PROCESS root. A host running several sessions under one
process root can additionally NARROW the root per scope — a session or fiber
— with `narrow_workspace_root` (issue #3919): the narrowed root is inherited
by whatever the scope starts (a ContextVar, so asyncio tasks and cordis
fibers copy it), is validated against the root already in force so it is
never wider than the process root, and a request that would widen is refused
by name. While a scope is active, `workspace_root()` returns the narrowed
root, so the whole jail — named endpoints, sidecars, inverse sources and the
syscall-time walk — confines to it, and a write into another session's active
scoped root is refused with a message naming both roots.

Without binding, the root is opened by name once per operation; moving or
replacing it remains out of scope for that legacy mode. The opt-in Python API
`revl.fs_workspace.bind_workspace_root` instead pins a physical directory for
the process lifetime. Bound paths are absolute names under an immutable label,
not paths to reopen: every lookup starts from the pinned fd, including sidecars
and inverse sources. Root renames continue on the original directory. Bound
mode refuses symlinks and relative paths rather than widening the legacy jail.

The ts tier (`backends/typescript/revl_fs_ts.ts`) carries this same shape now:
the same `PATH_FAMILIES` enumeration, the same table-driven totality wrapper,
the same sidecar-restricted inverse sources, the same `EMULTILINK` refusal and
the same `(st_dev, st_ino)` landing check, with its own guard scan in
`backends/typescript/tests/fs_confinement_families.test.ts`. The one thing it
cannot carry is THIS module's directory-fd walk: node's `fs` exposes no `*at()`
syscall, so the ts guard `lstat`-walks the components immediately before each
syscall and leans on `O_NOFOLLOW` plus an fd-identity check instead. That is
stated as a narrowing rather than an equivalence in its module docstring.
"""

from __future__ import annotations

import contextlib
import contextvars
import errno
import functools
import hashlib
import hmac
import os
import re
import stat
import threading
import uuid
from typing import NamedTuple

#: The environment variable naming the session workspace root (py tier).
WORKSPACE_ENV = "REVL_FS_WORKSPACE"

#: Subdirectory names, inside the root, that hold the reversal machinery.
#: Both are inside the workspace root (must #3), so a target under them still
#: passes `resolve_within`.
GARBAGE_DIRNAME = ".revl-fs-garbage"
PREIMAGE_DIRNAME = ".revl-fs-preimage"

#: The sidecar `kind` tokens `fresh_sidecar`/`resolve_sidecar` speak, mapped to
#: their directory name. `rm` parks in `garbage`; `write` snapshots in
#: `preimage`.
SIDECAR_KINDS = {"garbage": GARBAGE_DIRNAME, "preimage": PREIMAGE_DIRNAME}

#: Every family of paths in this slice that can reach a filesystem syscall, and
#: the guard entry points that family must route through. This table IS the
#: single-choke-point claim, stated so it can be tested:
#: `tests/test_fs_confinement_families.py` asserts the family set, and scans the
#: `@py` bodies of `stdlib/fs.rvl` to prove every mutating call is one of the
#: `syscall-time` entry points and every path handed to one was bound from a
#: family 1-3 guard. Adding a family means editing this table and that test.
PATH_FAMILIES: dict[str, tuple[str, ...]] = {
    "named-endpoint": ("resolve_within",),
    "sidecar-directory": ("garbage_dir", "preimage_dir", "fresh_sidecar"),
    "inverse-source": ("resolve_sidecar",),
    "syscall-time": ("open_confined_write", "write_through", "snapshot_preimage",
                     "confirm_landed", "replace_confined",
                     "install_captured_sidecar", "park_captured_sidecar",
                     "install_parked_sidecar", "remove_confined",
                     "mkdir_confined", "rmdir_confined", "close_handle",
                     "discard_write"),
}

#: Read-only helpers an `@py` body may call. They observe and mutate nothing,
#: so they belong to no family; listing them here is what lets the family scan
#: refuse EVERYTHING else, instead of maintaining a hand-kept exception list in
#: the test.
#:
#: They are also what `stdlib/fs.rvl`'s OBSERVATION externs (`resolve_within`,
#: `lexists`, `is_dir`) are built from. Observation is the half of this module a
#: consumer's own host body legitimately needs — "may I look at this path, and
#: what is there?" — and before those externs existed the only way to reach it
#: from a user-origin `@ts` body was to guess a relative specifier into the
#: install tree. Widening this tuple is still a deliberate edit: a read helper
#: is a new way to LOOK at the filesystem through the jail, and it must be
#: listed before a body may call it.
#:
#: `same_file_identity` and `path_relation` are the one deliberate exception to
#: "through the jail": they answer a question ABOUT the boundary rather than
#: inside it — whether two spellings name the same file on disk — so they take
#: ARBITRARY absolute or relative paths and never consult the workspace root.
#: That is what `stdlib/fs.rvl`'s `same_file`/`relation` need: an operator grant
#: is checked against the application's own state directory, the user's home and
#: the filesystem root, all of which live outside any session workspace. They
#: observe identity only (device and inode along each resolved ancestry), never
#: content, and every failure is a named `FsOpError` — never a guessed answer.
READ_HELPERS: tuple[str, ...] = ("lexists_confined", "is_dir_confined",
                                 "read_pinned_confined", "read_bytes_confined",
                                 "read_text_confined", "list_dir_confined",
                                 "same_file_identity", "path_relation")

#: Which positional arguments of a `syscall-time` entry point are PATHS (and so
#: must have come from a family 1-3 guard). The rest are handles or data.
SYSCALL_PATH_ARGS: dict[str, tuple[int, ...]] = {
    "open_confined_write": (0,),
    "write_through": (),
    "snapshot_preimage": (),
    "confirm_landed": (),
    "replace_confined": (0, 1),
    "install_captured_sidecar": (0, 1),
    "park_captured_sidecar": (0, 1),
    "install_parked_sidecar": (0, 1),
    "remove_confined": (0,),
    "mkdir_confined": (0,),
    "rmdir_confined": (0,),
    "close_handle": (),
    "discard_write": (),
}

_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

#: `os.stat` as CPython registered it, snapshotted at import for the same
#: reason `_DIRFD_WALK_REQUIRED` is: the capability SETS are read live (a test
#: narrows them to simulate a host without the walk), but the function OBJECTS
#: must be the ones the interpreter put in those sets. Reading `os.stat` back
#: off the module at call time asks a different question — "what is `os.stat`
#: right now?" — which a caller that wraps or patches it for its own reasons
#: answers wrongly, making a capable host refuse its own confined walk.
_STAT_FN = os.stat

#: The `os` operations the confined walk performs with `dir_fd=` (the component
#: walk and the leaf open, the no-follow stat, and the four mutations). This is
#: the same set `bind_workspace_root` requires for a PINNED root; the unpinned
#: path needs exactly these, and used to discover their absence one syscall at a
#: time — as `EACCES` from `os.open(dir)`, misreported as a lost race (#1946).
_DIRFD_WALK_REQUIRED: tuple = (os.open, _STAT_FN, os.mkdir, os.unlink,
                               os.rmdir, os.rename)


def dirfd_walk_supported() -> bool:
    """True iff this host's `os` can run the confined directory-fd walk.

    False on Windows, where `os.supports_dir_fd` is empty, `O_DIRECTORY` and
    `O_NOFOLLOW` do not exist, and a directory cannot be opened as a descriptor.
    A host without the walk cannot confine a witnessed mutation — the walk IS
    the confinement — so every mutation refuses with `ENOTSUP` rather than
    falling back to a name-based syscall that would reopen the check-to-syscall
    window. `os.stat(..., follow_symlinks=False)` is included because the walk's
    leaf checks (`_leaf_is_handle`, `_bound_stat`) rely on it; `os.utime(fd=)`
    and `os.pread` are NOT, because only the pinned path uses those and
    `pinned_workspace_supported` checks them."""
    return bool(
        _O_DIRECTORY
        and _O_NOFOLLOW
        and all(fn in os.supports_dir_fd for fn in _DIRFD_WALK_REQUIRED)
        and _STAT_FN in os.supports_follow_symlinks
    )


def pinned_workspace_supported() -> bool:
    """True iff this host can host the PINNED workspace contract.

    This is `bind_workspace_root`'s entire gate in one place, so a caller that
    has to decide whether the pinned path can run at all asks exactly the
    question the binder answers. A host can have the confined walk and still
    lack the two calls only the pinned read uses: `utime(fd=)` and `pread`.
    Windows lacks the walk (and, in CPython, `os.pread`), so it refuses at the
    binder with `ENOTSUP`; a pinned-path test on that host must skip rather than
    report the refusal as a failure."""
    return bool(
        dirfd_walk_supported()
        and os.utime in os.supports_fd
        and hasattr(os, "pread")
    )

#: The supported host binding contract, also exported by `revl.fs_workspace`.
PINNED_ROOT_API_VERSION = 1
COMMITTED_SIDECAR_API_VERSION = 1
COMMITTED_SIDECAR_CLEANUP_API_VERSION = 1


class _PinnedRoot(NamedTuple):
    fd: int
    label: str
    dev: int
    ino: int


_pinned_root: _PinnedRoot | None = None
_workspace_used = False
_binding_lock = threading.Lock()


class FsOpError(Exception):
    """A witnessed fs op (or its inverse) could not run. Carries the same
    (code, message, path) shape the `FsError` witness record uses, so an `@py`
    body can turn it straight into an `Err(...)` on the forward path."""

    def __init__(self, code: str, message: str, path: str = "") -> None:
        super().__init__(f"{code}: {message} ({path})")
        self.code = code
        self.message = message
        self.path = path

    def as_error(self) -> dict:
        """The `FsError` record shape, for a forward op's `Err(...)` branch."""
        return {"code": self.code, "message": self.message, "path": self.path}


class ConfinementError(FsOpError):
    """The boundary refusal specifically: a path (a target, a sidecar, or an
    inverse's source) did not resolve inside the session workspace root, or no
    root was configured. A subclass of `FsOpError` so a body needs one `except`
    clause, and a distinct type so a caller (and the test suite) can tell a
    confinement refusal from an ordinary `ENOENT`."""


# ---------------------------------------------------------------------------
# totality: every guard entry point raises FsOpError or nothing (item 422 F6)
# ---------------------------------------------------------------------------

def _sanitized(path) -> str:
    """A path safe to put in a refusal's `path` field. A NUL cannot survive
    into a log line or a WAL witness verbatim, so it is escaped; anything that
    is not a string at all is repr'd rather than crashing the refusal."""
    if not isinstance(path, str):
        return repr(path)
    return path.replace("\x00", "\\x00")


def refuse_unusable_path(path) -> None:
    """Refuse a path no filesystem name can hold, BEFORE any syscall sees it.

    The only member today is the embedded NUL: `os.path.realpath` calls `lstat`,
    which raises `ValueError("embedded null character in path")` rather than an
    `OSError`, so it escaped the `except FsOpError` every `@py` body wraps its
    work in and broke fs.rvl's `-> Result[_, FsError]` contract (item 422 F6).
    Raised as an `EINVAL` `FsOpError`, so the body's existing `Err` arm handles
    it like every other refusal.

    The message names what the author can do (item 274): the nearest allowed
    space is the same call with the NUL removed, and the whole allowed space is
    stated, because a NUL usually means a byte string or a length-prefixed
    buffer was pasted in where a name belongs."""
    if isinstance(path, str) and "\x00" in path:
        raise FsOpError(
            "EINVAL",
            "path contains a NUL byte, which no filesystem name can hold; pass "
            "the same path with the NUL removed. A witnessed fs path is a "
            "plain name, relative to the session workspace root or absolute "
            "inside it, never raw bytes or a length-prefixed buffer",
            _sanitized(path),
        )


def _errno_code(exc: OSError) -> str:
    """`ENOENT`, `ELOOP`, ... for an errno the guard did not translate itself.
    Falls back to `EIO` for an `OSError` carrying no recognisable errno, so the
    `FsError.code` tag is always a short machine token."""
    name = errno.errorcode.get(exc.errno or 0)
    return name or "EIO"


def _make_total(name: str, fn):
    """Wrap one guard entry point so it raises `FsOpError` or nothing.

    Applied over `PATH_FAMILIES` + `READ_HELPERS` at import, so the enumeration
    that states the choke point is also what states the totality: a fifth entry
    point is total the moment it is listed, and cannot be added to the table
    without gaining the property. An `FsOpError` (`ConfinementError` included)
    passes through untouched, the guard's own refusals already carry a code, a
    sentence and a path, and re-wrapping them would flatten the confinement
    refusal a caller and the test suite distinguish by type."""
    @functools.wraps(fn)
    def total(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except FsOpError:
            raise
        except ValueError as exc:
            raise FsOpError(
                "EINVAL",
                f"{name} was handed a path the host cannot express ({exc})",
                _sanitized(args[0] if args else ""),
            ) from None
        except OSError as exc:
            raise FsOpError(
                _errno_code(exc),
                f"{name} failed ({exc.strerror or exc})",
                _sanitized(getattr(exc, "filename", None)
                           or (args[0] if args else "")),
            ) from None
    total.is_total_guard = True
    return total


def bind_workspace_root(root_fd: int, expected_dev: int, expected_ino: int,
                        *, root_label: str) -> None:
    """Pin a caller-owned directory before any workspace use, once per process.

    The private duplicate is non-inheritable and intentionally retained until
    process exit. There is no unbind/close: this module cannot prove that all
    sessions, write handles and retained witnesses have discharged their root.
    Binding never commits, aborts, or discards a witness.
    """
    global _pinned_root
    with _binding_lock:
        if _pinned_root is not None or _workspace_used:
            raise ConfinementError(
                "EBOUND", "workspace binding must precede all filesystem use "
                "and cannot be repeated", _sanitized(root_label))
        if not pinned_workspace_supported():
            raise ConfinementError(
                "ENOTSUP", "pinned workspace requires directory-fd and "
                "no-follow filesystem support", _sanitized(root_label))
        if (not isinstance(root_label, str) or not root_label
                or "\x00" in root_label or not os.path.isabs(root_label)
                or os.path.normpath(root_label) != root_label
                or root_label.startswith("//")
                or any(type(n) is not int or n < 0
                       for n in (root_fd, expected_dev, expected_ino))):
            raise ConfinementError(
                "EINVAL", "binding requires an absolute normalized root label "
                "and nonnegative integer descriptor/device/inode",
                _sanitized(root_label))
        fd = None
        try:
            fd = os.dup(root_fd)
            os.set_inheritable(fd, False)
            st = os.fstat(fd)
            if (not stat.S_ISDIR(st.st_mode)
                    or (st.st_dev, st.st_ino) != (expected_dev, expected_ino)):
                raise ConfinementError(
                    "EIDENTITY", "root descriptor is not the admitted directory",
                    root_label)
            label_fd = os.open(root_label, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW)
            try:
                named = os.fstat(label_fd)
                if (named.st_dev, named.st_ino) != (expected_dev, expected_ino):
                    raise ConfinementError(
                        "EIDENTITY", "root label does not name the admitted directory",
                        root_label)
            finally:
                os.close(label_fd)
            _pinned_root = _PinnedRoot(fd, root_label, expected_dev, expected_ino)
            fd = None
        except (ValueError, OverflowError) as exc:
            raise ConfinementError(
                "EINVAL", f"cannot represent workspace binding ({exc})",
                _sanitized(root_label)) from None
        except OSError as exc:
            raise ConfinementError(
                _errno_code(exc), f"cannot bind workspace ({exc})",
                root_label) from None
        finally:
            if fd is not None:
                os.close(fd)


def process_workspace_root() -> str:
    """The PROCESS-level workspace root: the pinned binding's label when one
    is bound, else the realpath-resolved `REVL_FS_WORKSPACE` directory.

    Raises `ConfinementError` when unset: an fs op with no configured root is
    refused, never silently allowed to touch the whole filesystem. This is the
    ceiling every scoped root is measured against (issue #3919); the root in
    force for the current scope is `workspace_root`."""
    binding = _binding_for_use()
    if binding is not None:
        return binding.label
    root = os.environ.get(WORKSPACE_ENV)
    if not root:
        raise ConfinementError(
            "EWORKSPACE",
            f"no session workspace root configured (set {WORKSPACE_ENV})",
            "",
        )
    real = os.path.realpath(root)
    if not os.path.isdir(real):
        raise ConfinementError(
            "EWORKSPACE",
            "configured session workspace root is not a directory",
            real,
        )
    return real


def workspace_root() -> str:
    """The workspace root in force for the CURRENT scope: the innermost root
    narrowed by `narrow_workspace_root` when a session/fiber scope is active
    (issue #3919), else the process root (`process_workspace_root`).

    Every guard entry point reads the root through here, so a narrowed scope
    confines the whole jail — named endpoints, sidecar directories, inverse
    sources and the syscall-time walk alike — to the scoped root, and a scope
    can never be wider than the process root because narrowing is validated
    against the root already in force."""
    scope = _scoped_roots_var.get()
    if scope:
        return scope[-1]
    return process_workspace_root()


def _binding_for_use() -> _PinnedRoot | None:
    global _workspace_used
    with _binding_lock:
        _workspace_used = True
        return _pinned_root


def _is_within(root: str, real: str) -> bool:
    """True iff `real` is the root itself or a descendant of it. Compares
    realpath'd, normalized absolute paths; the `+ os.sep` guards against a
    sibling whose name merely shares the root as a prefix (`/ws` vs `/ws-evil`)."""
    return real == root or real.startswith(root + os.sep)


# ---------------------------------------------------------------------------
# scoped roots: a workspace root narrowed to a session/fiber (issue #3919)
# ---------------------------------------------------------------------------
# One process root cannot tell two sessions apart, so the guard also accepts
# a root NARROWED to a scope smaller than the process. The scope's root stack
# lives in a ContextVar: anything the scope starts (an asyncio task, a cordis
# fiber) copies the current context and so inherits the narrowed root, while a
# sibling session running in the same process keeps its own. A narrowed root
# is validated against the root ALREADY in force, so it is never wider than
# its enclosing scope — and the outermost scope is never wider than the
# process root. Attempting to widen is refused by name. A process-wide
# registry of the ACTIVE scoped roots lets a confinement refusal name the
# sibling session root that contains the refused target, so "session A wrote
# into session B's root" is legible in the refusal itself.

#: Version of the scoped-root host API, exported by `revl.fs_workspace`.
SCOPED_ROOT_API_VERSION = 1

#: The current scope's stack of narrowed roots (innermost last), as a
#: ContextVar so a fiber/task started inside the scope inherits it.
_scoped_roots_var: contextvars.ContextVar = contextvars.ContextVar(
    "revl_scoped_workspace_roots", default=None)

#: Process-wide registry of active scoped roots: realpath'd label -> refcount.
#: Deliberately NOT context-local: session A's refusal must be able to name
#: session B's root when both run under one process root.
_scoped_registry: dict[str, int] = {}
_scoped_registry_lock = threading.Lock()


def _register_scoped_root(label: str) -> None:
    with _scoped_registry_lock:
        _scoped_registry[label] = _scoped_registry.get(label, 0) + 1


def _unregister_scoped_root(label: str) -> None:
    with _scoped_registry_lock:
        remaining = _scoped_registry.get(label, 0) - 1
        if remaining > 0:
            _scoped_registry[label] = remaining
        else:
            _scoped_registry.pop(label, None)


def _sibling_scoped_root(real: str) -> str | None:
    """An ACTIVE scoped root (other than the one in force) that contains
    `real`, if any — the sibling session root a refused path landed in."""
    scope = _scoped_roots_var.get()
    current = scope[-1] if scope else None
    with _scoped_registry_lock:
        labels = list(_scoped_registry)
    for label in labels:
        if label != current and _is_within(label, real):
            return label
    return None


@contextlib.contextmanager
def narrow_workspace_root(path: str):
    """Narrow the workspace root to `path` for the current scope (a session
    or fiber), inherited by whatever the scope starts, for the duration of
    the `with` block.

    `path` is realpath-resolved and must be a directory inside the root
    ALREADY in force (`workspace_root()`), so a scope is never wider than its
    enclosing scope and the outermost scope is never wider than the process
    root. A request that would widen is refused BY NAME with `ESCOPE`, naming
    both the attempted root and the root in force. While the scope is active,
    `workspace_root()` returns the narrowed root, so every witnessed fs op —
    forward and inverse — is confined to it, and a path inside ANOTHER
    session's active scoped root is refused with a message naming both roots.
    """
    refuse_unusable_path(path)
    current = workspace_root()
    candidate = path if os.path.isabs(path) else os.path.join(current, path)
    real = os.path.realpath(os.path.normpath(candidate))
    if not os.path.isdir(real):
        raise ConfinementError(
            "ESCOPE",
            "scoped workspace root is not a directory",
            _sanitized(path),
        )
    if not _is_within(current, real):
        raise ConfinementError(
            "ESCOPE",
            f"scoped workspace root '{real}' would widen the root in force "
            f"'{current}'; a scope root is never wider than the process root",
            _sanitized(path),
        )
    _register_scoped_root(real)
    token = _scoped_roots_var.set((_scoped_roots_var.get() or ()) + (real,))
    try:
        yield real
    finally:
        _scoped_roots_var.reset(token)
        _unregister_scoped_root(real)


def scoped_workspace_root() -> str | None:
    """The narrowed root in force for the current scope, or None when the
    process root applies (issue #3919)."""
    scope = _scoped_roots_var.get()
    return scope[-1] if scope else None


def _escape_message(root: str, real: str) -> str:
    """The family-1 refusal text. When the refused path lands inside another
    session's ACTIVE scoped root, the message names BOTH roots, so a cross-
    session write is legible in the refusal itself (issue #3919)."""
    sibling = _sibling_scoped_root(real)
    if sibling is not None:
        return (
            f"path escapes the session workspace root '{root}': it lies "
            f"inside another session's scoped root '{sibling}'"
        )
    return "path escapes the session workspace root"


def _refuse_unnormalised(path: str) -> None:
    """Refuse a syscall-time path that `resolve_within` did not produce.

    `resolve_within` returns an absolute, symlink-resolved, normalised path, so
    a path that `os.path.normpath` would change, or that carries a `..`
    component, was never admitted by it. The directory walk below uses
    `os.path.relpath`, which collapses `..` and would then open the real parent
    of the root: a string prefix test alone lets `<root>/../outside/x` through.
    The pinned tier already refuses this in `_bound_path`."""
    if (not isinstance(path, str) or ".." in path.split(os.sep)
            or os.path.normpath(path) != path):
        raise ConfinementError(
            "EOUTSIDE", "syscall-time paths must be normalised paths inside "
            "the session workspace root", _sanitized(path))


def _bound_path(path: str) -> str:
    """Validate a label-relative namespace without consulting any pathname."""
    root = workspace_root()
    refuse_unusable_path(path)
    if (not isinstance(path, str) or not os.path.isabs(path)
            or path.startswith("//")
            or ".." in path.split(os.sep)):
        raise ConfinementError(
            "EOUTSIDE", "bound paths must be absolute original-root-label "
            "paths without parent traversal", _sanitized(path))
    real = os.path.normpath(path)
    if real != root and not real.startswith(root.rstrip(os.sep) + os.sep):
        raise ConfinementError(
            "EOUTSIDE", "path escapes the bound workspace label", real)
    return real


def _root_dirfd() -> int:
    """The descriptor every mutation walks down from — and the host-capability
    gate (issue #1946).

    A host whose `os` cannot walk with directory fds cannot confine a witnessed
    mutation at all, so the refusal belongs HERE: every mutating entry point
    (`open_confined_write`, `replace_confined`, `remove_confined`,
    `mkdir_confined`, `rmdir_confined`) needs this descriptor before it performs
    its first syscall, so `write`/`rm`/`mkdir`/`move` all fail with a named
    `ENOTSUP` before touching the filesystem. Without the gate the first syscall
    failed instead — `os.open(dir, O_DIRECTORY)` is `EACCES` on Windows, which
    `open_confined_write`'s generic `OSError` branch misread as `EOUTSIDE`, a
    lost race that never happened. The read-only surface does not come through
    here, so it keeps working on such a host."""
    root = workspace_root()
    if not dirfd_walk_supported():
        raise ConfinementError(
            "ENOTSUP",
            "witnessed fs mutations are not supported on this platform: the "
            "confinement needs directory descriptors (os.supports_dir_fd) plus "
            "O_DIRECTORY and O_NOFOLLOW to close the window between the "
            "membership check and the syscall, and this host's os module does "
            "not provide them (on Windows a directory cannot be opened as a "
            "descriptor at all). The operation was refused before it touched "
            "the filesystem; read-only checks (resolve_within, lexists, "
            "is_dir) are unaffected",
            root,
        )
    if _pinned_root is None:
        return os.open(root, os.O_RDONLY | _O_DIRECTORY)
    fd = os.dup(_pinned_root.fd)
    try:
        st = os.fstat(fd)
        if (not stat.S_ISDIR(st.st_mode)
                or (st.st_dev, st.st_ino) != (_pinned_root.dev, _pinned_root.ino)):
            raise ConfinementError(
                "EIDENTITY", "pinned root descriptor lost its identity", root)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _bound_stat(real: str):
    """No-follow lookup; missing names alone mean absence, not refusal."""
    real = _bound_path(real)
    if real == workspace_root():
        fd = _root_dirfd()
        try:
            return os.fstat(fd)
        finally:
            os.close(fd)
    parent, leaf = _split(real)
    try:
        fd = _open_dirfd(parent)
    except FileNotFoundError:
        return None
    try:
        try:
            return os.stat(leaf, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
    finally:
        os.close(fd)


def _resolve_bound(path: str) -> str:
    real = _bound_path(path)
    root = workspace_root()
    rel = os.path.relpath(real, root)
    parts = [] if rel == os.curdir else rel.split(os.sep)
    fd = _root_dirfd()
    try:
        for index, part in enumerate(parts):
            try:
                st = os.stat(part, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                break
            if stat.S_ISLNK(st.st_mode):
                raise ConfinementError(
                    "EOUTSIDE", "bound workspace paths may not contain symlinks",
                    real)
            if index < len(parts) - 1:
                nxt = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                              dir_fd=fd)
                os.close(fd)
                fd = nxt
    finally:
        os.close(fd)
    return real


def finalize_committed_sidecar(path: str, expected_sha256: str, *,
                               expected_dev: int, expected_ino: int) -> None:
    """Delete one captured, committed preimage under exclusive metadata access.

    Trusted host only: the caller must hold exclusive sidecar-directory write
    ownership, drain cooperative actors/inverses, and possess both captured
    witness ownership and durable acknowledgment of the actual session commit.
    This helper proves none of those lifecycle facts. POSIX has no portable
    inode-conditional unlink; external writers violating exclusivity can race
    the final check and unlink. Detectable mismatch and missing evidence raise.
    """
    if _binding_for_use() is None:
        raise ConfinementError(
            "EWORKSPACE", "committed sidecar finalization requires a pinned root",
            _sanitized(path))
    if (not isinstance(expected_sha256, str)
            or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
            or any(type(n) is not int or n < 0
                   for n in (expected_dev, expected_ino))):
        raise FsOpError(
            "EINVAL", "finalization requires a lowercase SHA-256 digest and "
            "captured nonnegative device/inode integers", _sanitized(path))
    real = _bound_path(path)
    parent, leaf = _split(real)
    if (real != path
            or parent != os.path.join(workspace_root(), PREIMAGE_DIRNAME)
            or re.fullmatch(r"pre-[0-9a-f]{32}", leaf) is None):
        raise ConfinementError(
            "EOUTSIDE", "only an exact runtime preimage sidecar may be finalized",
            real)
    try:
        dirfd = _open_dirfd(parent)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            raise ConfinementError(
                "EOUTSIDE", "preimage directory is not a no-follow directory",
                real) from None
        raise
    try:
        directory = os.fstat(dirfd)
        if (directory.st_uid != os.geteuid()
                or stat.S_IMODE(directory.st_mode) & 0o077):
            raise ConfinementError(
                "EOUTSIDE", "preimage directory must be owned by the caller "
                "and private (no group/other permissions)", real)
        try:
            fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                         dir_fd=dirfd)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                raise ConfinementError(
                    "EOUTSIDE", "preimage sidecar may not be a symlink", real) from None
            raise
        try:
            before = os.fstat(fd)
            if not stat.S_ISREG(before.st_mode):
                raise ConfinementError(
                    "EOUTSIDE", "preimage sidecar must be a regular file", real)
            if ((before.st_dev, before.st_ino) != (expected_dev, expected_ino)
                    or before.st_nlink != 1):
                raise ConfinementError(
                    "EIDENTITY", "preimage sidecar identity or link count changed",
                    real)
            digest = hashlib.sha256()
            while chunk := os.read(fd, 1 << 20):
                digest.update(chunk)
            after = os.fstat(fd)
            named = os.stat(leaf, dir_fd=dirfd, follow_symlinks=False)

            def identity(st: os.stat_result):
                return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink,
                        st.st_size, st.st_mtime_ns, st.st_ctime_ns)

            if (digest.hexdigest() != expected_sha256
                    or identity(before) != identity(after)
                    or identity(after) != identity(named)):
                raise ConfinementError(
                    "EIDENTITY", "preimage sidecar contents or identity changed",
                    real)
            os.unlink(leaf, dir_fd=dirfd)
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)


# ---------------------------------------------------------------------------
# runtime-owned committed-sidecar cleanup (item 486)
# ---------------------------------------------------------------------------
# `finalize_committed_sidecar` proves none of the lifecycle facts it needs: the
# host reconstructs the sidecar's ownership, asserts the actual commit landed,
# and calls the finalizer with the pieces spread across its own bookkeeping.
# This handle folds ownership AND commit-acknowledgment into one opaque token
# the runtime issues, so a host holds a thing it cannot forge instead of a
# recipe it must reassemble. The exclusivity premise is unchanged: the handle
# owns cleanup only under the exclusive sidecar-metadata access revl already
# requires, and makes no claim that a portable `unlink` is atomic against an
# external writer violating it.


class CleanupOutcome(NamedTuple):
    """What one committed-sidecar cleanup attempt achieved.

    `completed` is True only when the runtime removed the owned preimage (this
    run, or an earlier run of the same handle). Otherwise the sidecar is
    UNRESOLVED and `(code, message, path)` carry the finalizer's own refusal
    verbatim, so a host can drain cooperative actors and retry the same handle
    rather than reconstruct the failure from a raised exception."""

    completed: bool
    code: str | None = None
    message: str | None = None
    path: str | None = None

    @property
    def state(self) -> str:
        return "completed" if self.completed else "unresolved"


class _CommitReceiptGrant:
    """Module-private capability. The singleton never leaves this module, so a
    host cannot construct a `CommittedSidecarReceipt` directly: it must obtain
    one from the runtime commit path, which is the only place the actual-commit
    acknowledgment the finalizer refuses to assume actually exists."""

    __slots__ = ()


_COMMIT_RECEIPT_GRANT = _CommitReceiptGrant()


class CommittedSidecarReceipt:
    """Opaque, runtime-issued proof that a session commit was durably
    acknowledged for one captured preimage sidecar.

    Minted only by `issue_committed_sidecar_receipt`, which the trusted commit
    path calls once it holds the durable acknowledgment `finalize_committed_
    sidecar` leaves to the host. A `CommittedSidecarCleanup` refuses to act
    without one, so ownership and commit-ack stop being scattered host state and
    ride inside a single unforgeable token. Single use: binding it to a cleanup
    handle consumes it, so one receipt authorizes cleanup of exactly the one
    sidecar it named."""

    __slots__ = ("_dev", "_ino", "_path", "_sha256", "_spent")

    def __init__(self, grant, *, path, expected_sha256, expected_dev,
                 expected_ino) -> None:
        if grant is not _COMMIT_RECEIPT_GRANT:
            raise ConfinementError(
                "ERECEIPT", "a committed-sidecar receipt may only be issued by "
                "the runtime commit path", _sanitized(path))
        # Validate the finalizer's argument shape up front, so a receipt can
        # never encode a target the finalizer would only reject later.
        if (not isinstance(expected_sha256, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_sha256) is None
                or any(type(n) is not int or n < 0
                       for n in (expected_dev, expected_ino))):
            raise FsOpError(
                "EINVAL", "a committed-sidecar receipt requires a lowercase "
                "SHA-256 digest and captured nonnegative device/inode integers",
                _sanitized(path))
        self._path = path
        self._sha256 = expected_sha256
        self._dev = expected_dev
        self._ino = expected_ino
        self._spent = False

    def _consume(self) -> tuple:
        if self._spent:
            raise ConfinementError(
                "ERECEIPT", "this committed-sidecar receipt was already bound to "
                "a cleanup handle", _sanitized(self._path))
        self._spent = True
        return (self._path, self._sha256, self._dev, self._ino)


def issue_committed_sidecar_receipt(path: str, expected_sha256: str, *,
                                    expected_dev: int,
                                    expected_ino: int) -> CommittedSidecarReceipt:
    """Mint a runtime receipt for one committed preimage sidecar.

    Trusted commit path only: call AFTER the actual session commit is durably
    acknowledged, passing the captured witness ownership (sidecar path, content
    digest, device, inode). This is where the acknowledgment the finalizer
    declines to assume is asserted. The runtime still cannot prove the host's
    storage flushed, so this widens nothing the finalizer docstring promised;
    it only gives that assertion one owner and one opaque carrier."""
    return CommittedSidecarReceipt(
        _COMMIT_RECEIPT_GRANT, path=path, expected_sha256=expected_sha256,
        expected_dev=expected_dev, expected_ino=expected_ino)


class CommittedSidecarCleanup:
    """Opaque, runtime-owned cleanup for one committed preimage sidecar.

    Constructed from a `CommittedSidecarReceipt`, so it cannot act without proof
    of a successful commit; the host no longer reconstructs the sidecar's
    ownership to call `finalize_committed_sidecar` itself. `run()` performs the
    finalize under the exclusive sidecar-metadata access revl already requires —
    it does NOT make `unlink` atomic against an external writer violating that
    exclusivity — and REPORTS completed vs. unresolved instead of raising the
    finalizer's refusal, so a lost race or a detectable mismatch is a retryable
    outcome rather than an exception the host must classify."""

    __slots__ = ("_dev", "_done", "_ino", "_path", "_sha256")

    def __init__(self, receipt: CommittedSidecarReceipt) -> None:
        if not isinstance(receipt, CommittedSidecarReceipt):
            raise ConfinementError(
                "ERECEIPT", "committed sidecar cleanup requires a runtime commit "
                "receipt", _sanitized(getattr(receipt, "_path", "")))
        self._path, self._sha256, self._dev, self._ino = receipt._consume()
        self._done = False

    @property
    def completed(self) -> bool:
        """Whether this handle has already removed its owned preimage."""
        return self._done

    def run(self) -> CleanupOutcome:
        """Attempt the finalize once and report the outcome.

        Idempotent after success: a completed handle re-reports completed
        without touching the filesystem again. On an unresolved outcome the
        handle stays live, so the host may drain actors and call `run()` again.
        """
        if self._done:
            return CleanupOutcome(True)
        try:
            finalize_committed_sidecar(
                self._path, self._sha256,
                expected_dev=self._dev, expected_ino=self._ino)
        except FsOpError as exc:
            return CleanupOutcome(False, exc.code, exc.message, exc.path)
        self._done = True
        return CleanupOutcome(True)


# ---------------------------------------------------------------------------
# family 1: named endpoints
# ---------------------------------------------------------------------------

def resolve_within(path: str) -> str:
    """Realpath `path` (must #1: symlinks resolved BEFORE the check) and refuse
    it unless it lands inside the session workspace root. Returns the resolved
    absolute path on success; raises `ConfinementError` otherwise.

    A relative `path` is taken relative to the workspace root. `os.path.realpath`
    resolves symlinks in every existing component and normalizes a
    non-existent leaf (a `write`/`mkdir` target that does not exist yet), so a
    symlinked parent directory is fully canonicalized before membership is
    tested — a link inside the root pointing outside is caught here, not
    followed.

    `..` is collapsed LEXICALLY before any link is resolved, exactly as the ts
    tier's `path.resolve` does. Otherwise a symlink at one component decides
    which directory the following `..` applies to, so whether a path is admitted
    reveals the link's target: a symlink oracle for any host path (#3235).

    This is the `named-endpoint` family's guard: every path an op is HANDED
    routes through it, forward ops and inverses alike (must #2). It is not the
    whole story — see `PATH_FAMILIES` for the other three families and their
    guards. A resolved path is a CHECKED path, not yet a safe syscall: the
    `syscall-time` helpers below are what actually reach the filesystem, and
    they re-establish containment through directory fds rather than trusting
    this string a second time."""
    # item 422 F6: refused BEFORE realpath, whose `lstat` would raise a
    # `ValueError` this module's callers do not catch. Family 1 is where every
    # caller-supplied path enters, so one check here covers the four forward ops
    # and every inverse endpoint (`resolve_sidecar` routes through here too).
    refuse_unusable_path(path)
    root = workspace_root()
    if _pinned_root is not None:
        return _resolve_bound(path)
    target = path if os.path.isabs(path) else os.path.join(root, path)
    real = os.path.realpath(os.path.normpath(target))
    if not _is_within(root, real):
        raise ConfinementError(
            "EOUTSIDE",
            _escape_message(root, real),
            # the CALLER's spelling, never `real`: the resolved path expands
            # every symlink outside the root, a fact about what lives there
            # (#3184)
            _sanitized(path),
        )
    return real


# ---------------------------------------------------------------------------
# the directory-fd walk: how a checked path becomes a safe syscall
# ---------------------------------------------------------------------------

def _open_dirfd(real_dir: str) -> int:
    """A directory fd for `real_dir`, obtained by opening the workspace root and
    then walking DOWN one component at a time with `O_NOFOLLOW`.

    This is what closes the check-to-syscall window. A path-based syscall
    re-traverses every component by name, so a concurrent writer that swaps a
    component for a symlink after `resolve_within` returns redirects the
    syscall. Walking with fds means each component is resolved exactly once,
    and `O_NOFOLLOW` refuses a symlink component outright (`ELOOP`), so the
    directory we end up holding is provably the one the membership check
    admitted — no component can be re-pointed underneath us.

    Raises `ConfinementError` if `real_dir` is not inside the root; propagates
    `OSError` (`ENOENT` for a missing component, `ELOOP` for a swapped one) for
    the caller to translate."""
    root = workspace_root()
    if _pinned_root is not None:
        real_dir = _bound_path(real_dir)
    else:
        _refuse_unnormalised(real_dir)
        if not _is_within(root, real_dir):
            raise ConfinementError(
                "EOUTSIDE", "path escapes the session workspace root", real_dir)
    fd = _root_dirfd()
    try:
        rel = os.path.relpath(real_dir, root)
        parts = [] if rel == os.curdir else rel.split(os.sep)
        for part in parts:
            nxt = os.open(part, os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW,
                          dir_fd=fd)
            os.close(fd)
            fd = nxt
    except BaseException:
        os.close(fd)
        raise
    return fd


def _split(real: str) -> tuple[str, str]:
    """A resolved path as (parent directory, leaf name), refusing the root
    itself — no op may replace or remove the workspace root."""
    root = workspace_root()
    if _pinned_root is not None:
        real = _bound_path(real)
    else:
        _refuse_unnormalised(real)
    if real == root:
        raise ConfinementError(
            "EWORKSPACE", "the workspace root itself is not a valid target", real)
    return os.path.dirname(real), os.path.basename(real)


# ---------------------------------------------------------------------------
# family 2: the sidecar directories and the files made inside them
# ---------------------------------------------------------------------------

def _sidecar_dir_real(kind: str, create: bool) -> str:
    """The resolved path of a sidecar directory, refusing a symlink.

    `os.makedirs(d, exist_ok=True)` — what this used to do — succeeds on a
    PRE-EXISTING SYMLINK, because its existence check follows links, and the
    old callers then returned the unresolved `d`. One symlink named
    `.revl-fs-garbage` or `.revl-fs-preimage` inside the workspace therefore
    redirected the whole reversal machinery outside the root. Here the
    directory is created through a fd on the root, then `lstat`ed through that
    same fd: a symlink is refused by TYPE, not merely resolved and compared, so
    a dangling link (which realpath alone normalizes happily) is caught too.
    `resolve_within` then confirms containment."""
    name = SIDECAR_KINDS[kind]
    root = workspace_root()
    rootfd = _root_dirfd()
    try:
        if create:
            try:
                os.mkdir(name, 0o700, dir_fd=rootfd)
            except FileExistsError:
                pass
        try:
            st = os.stat(name, dir_fd=rootfd, follow_symlinks=False)
        except FileNotFoundError:
            # not created yet and we were told not to create it: nothing can
            # legitimately live inside it, so name the (absent) directory.
            return os.path.join(root, name)
        if stat.S_ISLNK(st.st_mode):
            raise ConfinementError(
                "EOUTSIDE",
                f"the `{name}` sidecar directory is a symlink; the reversal "
                "machinery must live inside the session workspace root",
                os.path.join(root, name),
            )
        if not stat.S_ISDIR(st.st_mode):
            raise ConfinementError(
                "EWORKSPACE",
                f"the `{name}` sidecar path is not a directory",
                os.path.join(root, name),
            )
    finally:
        os.close(rootfd)
    return resolve_within(os.path.join(root, name))


def garbage_dir() -> str:
    """The session garbage directory, created inside the workspace root (must
    #3) and returned RESOLVED. `rm` renames its target in here; `unrm` renames
    it back out."""
    return _sidecar_dir_real("garbage", create=True)


def preimage_dir() -> str:
    """The preimage-snapshot directory, created inside the workspace root (must
    #3) and returned RESOLVED. `write` snapshots the target's preimage in here;
    `restore` reads it."""
    return _sidecar_dir_real("preimage", create=True)


def _sidecar_kind_of(real_dir: str) -> str:
    """The sidecar `kind` whose directory is `real_dir`, or a refusal. Keeps
    `fresh_sidecar` from being handed an arbitrary directory: the only places a
    sidecar may be made are the two the reversal machinery owns."""
    for kind in SIDECAR_KINDS:
        if real_dir == _sidecar_dir_real(kind, create=False):
            return kind
    raise ConfinementError(
        "EOUTSIDE",
        "a sidecar may only be created in the session garbage or preimage "
        "directory",
        real_dir,
    )


def fresh_sidecar(directory: str, tag: str) -> str:
    """A unique, non-colliding path inside `directory` for a snapshot or a
    parked file. The uuid keeps concurrent ops and repeated same-name removals
    from clobbering one another's sidecars (each rm/write gets its own).

    `directory` is re-resolved and required to BE one of the two sidecar
    directories, and the returned leaf is itself put through `resolve_within`,
    so the sidecar path is a guarded path and not merely a string joined onto a
    guarded one."""
    real_dir = resolve_within(directory)
    _sidecar_kind_of(real_dir)
    return resolve_within(os.path.join(real_dir, f"{tag}-{uuid.uuid4().hex}"))


# ---------------------------------------------------------------------------
# family 3: an inverse's source endpoint
# ---------------------------------------------------------------------------

def resolve_sidecar(path: str, kind: str) -> str:
    """The guard for an inverse's SOURCE endpoint: `restore`'s `preimage`,
    `unrm`'s `garbage`.

    Confinement to the root is necessary but not sufficient here. The inverses
    are `pure` (item 243 rule 3 leaves no capability-scoped spelling for them —
    see the module docstring), so this is a capability-free primitive callable
    from any pure position, and `os.replace` is a rename: whatever it names as a
    source is REMOVED from where it lives. Admitting any confined path would
    still make the inverses an arbitrary move-anything-inside-the-workspace
    primitive, and admitting an unconfined one made them a steal-and-destroy
    primitive for the whole filesystem.

    So the source is restricted to the matching sidecar directory: an inverse
    may consume only a sidecar this workspace itself produced. Returns the
    resolved path (which may not exist — the caller checks, because a replayed
    inverse whose sidecar is already consumed must no-op, item 243 rule 5);
    raises `ConfinementError` for anything else."""
    real = resolve_within(path)
    real_dir = _sidecar_dir_real(kind, create=False)
    if os.path.dirname(real) != real_dir or real == real_dir:
        raise ConfinementError(
            "EOUTSIDE",
            f"an inverse may only consume a sidecar from the session {kind} "
            "directory",
            real,
        )
    return real


# ---------------------------------------------------------------------------
# family 4: the mutations themselves
# ---------------------------------------------------------------------------

class WriteHandle:
    """An open, verified write fd plus what the caller needs to finish the op.

    Holding the fd across the snapshot and the write is the point: containment,
    file type and link count were established ON THIS FD, and every subsequent
    step uses the fd rather than re-walking the name."""

    __slots__ = ("fd", "real", "created", "mode", "atime_ns", "mtime_ns",
                 "dev", "ino", "size", "preimage", "capture")

    def __init__(self, fd: int, real: str, created: bool, st) -> None:
        self.fd = fd
        self.real = real
        self.created = created
        self.mode = stat.S_IMODE(st.st_mode)
        self.atime_ns = st.st_atime_ns
        self.mtime_ns = st.st_mtime_ns
        #: Identity of the ORIGINAL held target inode, captured from the fstat
        #: of the fd `open_confined_write` verified, BEFORE any content mutation
        #: (issue #523). `(dev, ino)` is what an inode-swap of same-named,
        #: same-BYTE content cannot forge: a replacement file has a different
        #: `ino`, so a receipt bound to this identity is not satisfied by the
        #: new inode's facts. `size` is the original length; the digest is
        #: computed on demand from the held fd (`original_receipt`), never by
        #: reopening the path.
        self.dev = st.st_dev
        self.ino = st.st_ino
        self.size = st.st_size
        #: the preimage sidecar `snapshot_preimage` took, so `discard_write`
        #: can remove it when the write is abandoned after the snapshot. The
        #: body cannot clean it up itself: the AST scan requires every path
        #: reaching a mutation to be bound from a family 1-3 guard, and a
        #: snapshot's return value is not one.
        self.preimage = ""
        #: identity of the preimage SIDECAR as `snapshot_preimage` captured it
        #: (issue #1016), carried on the witness so the inverse can prove the
        #: file it is about to install is still the one that was captured. The
        #: forward path's `original_receipt` names the TARGET inode; this names
        #: the snapshot's. Empty until a snapshot is taken.
        self.capture = {}


#: How many times `_open_leaf` retries the open/create pair before giving up.
#: Only a writer racing the very same leaf can consume an attempt, and each
#: attempt is one syscall, so a small bound is enough to keep an honest
#: concurrent creation from failing while refusing to spin against a hostile one.
_OPEN_ATTEMPTS = 8


def _open_leaf(dirfd: int, leaf: str, real: str,
               create: bool = True) -> tuple[int, bool]:
    """Open `leaf` inside the already-verified directory fd, creating it if it
    does not exist, and report which happened.

    When `create` is False the leaf is opened existing-only: the `O_CREAT`
    branch is never taken, so a missing target is refused (`ENOENT`) with no
    inode created and no create/unlink cycle. This is the mode a positive
    content expectation needs — the target must already be there to satisfy the
    recorded content, and creating it just to refuse it would be a fail-open
    (issue #626). With `create` True (the default) the original create-or-open
    behaviour is unchanged.

    `O_NOFOLLOW` is the point: `resolve_within` saw a real file (or nothing),
    so a symlink here means the leaf was swapped after the check — refused as a
    confinement failure, never followed. The open/create pair races against a
    concurrent writer of the same name in both directions (the file can appear
    between the open and the create, or vanish between the create and the
    retry), so it retries a bounded number of times rather than surfacing the
    raw errno.

    The fd is `O_RDWR`, not `O_WRONLY`, because the preimage snapshot is read
    back out of this very fd (`snapshot_preimage`) rather than reopening the
    target by name — reading the name a second time is exactly the race the fd
    exists to avoid. A target the process may write but not read is therefore
    refused (`EACCES` from the open), which is the honest outcome: without read
    access there is no preimage, and without a preimage the write is not
    reversible."""
    for _ in range(_OPEN_ATTEMPTS):
        try:
            return os.open(leaf, os.O_RDWR | _O_NOFOLLOW | _O_NONBLOCK,
                           dir_fd=dirfd), False
        except FileNotFoundError:
            if not create:
                # Existing-only open: the target is not there and this mode may
                # not create it, so refuse now — before any inode exists. No
                # `O_CREAT` open is attempted, so there is no create/unlink
                # cycle and the target namespace is left byte-unchanged.
                raise FsOpError(
                    "ENOENT",
                    "write target does not exist and this open was not "
                    "permitted to create it",
                    real,
                ) from None
        except IsADirectoryError:
            raise FsOpError(
                "ENOTFILE", "write target exists and is not a regular file",
                real) from None
        except OSError as exc:
            # ELOOP: the leaf is a symlink now, though `resolve_within` saw a
            # real file. That is exactly the swapped-component race, refused.
            raise ConfinementError(
                "EOUTSIDE",
                f"the write target changed under the confinement check "
                f"({exc.strerror})",
                real,
            ) from None
        try:
            # 0o600, not the 0o666 `open()` itself would pass: a file this
            # module creates inside the confined root is owner-only, so a
            # permissive umask cannot widen it. Matches the sidecar create
            # below (which then `fchmod`s back to the preimage's own mode).
            return os.open(leaf, os.O_RDWR | os.O_CREAT | os.O_EXCL, 0o600,
                           dir_fd=dirfd), True
        except FileExistsError:
            continue
    raise FsOpError(
        "ERACE",
        "the write target kept appearing and vanishing under a concurrent "
        "writer, so no open could be verified",
        real,
    )


def open_confined_write(path: str, *, create: bool = True) -> WriteHandle:
    """Open `path` for writing, inside the root, without a check-to-syscall
    window and without a hardlink write-through.

    Order matters: resolve (family 1), walk to the parent through directory fds
    with `O_NOFOLLOW` (so no component can be swapped after the check), open the
    leaf with `O_NOFOLLOW` (so the leaf itself cannot be swapped for a symlink
    in the window that remains), and only THEN `fstat` the fd to decide whether
    the file is writable at all. Nothing is truncated by the open, so a refusal
    leaves the target byte-identical.

    `create` (keyword-only, default True) chooses create-or-open vs existing-
    only. With `create` False a missing leaf is refused (`ENOENT`) instead of
    being created: the mode a positive content expectation uses, so that a
    guarded write against a target that recorded content can be refused with no
    inode ever created (issue #626). `create` is not a path argument, so the
    `SYSCALL_PATH_ARGS` contract for this entry point (positional arg 0 only) is
    unchanged.

    Refusals, all as `FsOpError` (an `Err` on the forward path, which registers
    no inverse):
      * `EOUTSIDE`   - outside the root, or a symlink appeared where the check
        saw a real file (a lost race, refused rather than followed);
      * `ENOENT`     - the parent directory does not exist (we create no
        directories, so the inverse leaves zero residue); or, when `create` is
        False, the target leaf itself does not exist (refused before any inode
        is created);
      * `ENOTFILE`   - the target exists and is not a regular file;
      * `EMULTILINK` - the target has more than one link. `realpath` cannot see
        through a hardlink and writing through the fd would still mutate the
        shared inode, so a multiply-linked target is refused outright;
      * `ERACE`      - a concurrent writer kept the leaf appearing and vanishing
        for more attempts than `_open_leaf` will spend."""
    real = resolve_within(path)
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError("ENOENT", "parent directory does not exist", real) from None
    except ConfinementError:
        raise
    except OSError as exc:
        raise ConfinementError(
            "EOUTSIDE",
            f"the path to the write target changed under the confinement check "
            f"({exc.strerror})",
            real,
        ) from None
    try:
        fd, created = _open_leaf(dirfd, leaf, real, create=create)
    finally:
        os.close(dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsOpError(
                "ENOTFILE", "write target exists and is not a regular file", real)
        if st.st_nlink > 1:
            raise FsOpError(
                "EMULTILINK",
                "write target has more than one hard link, so the write would "
                "reach an inode the workspace boundary cannot confine",
                real,
            )
    except BaseException:
        os.close(fd)
        raise
    return WriteHandle(fd, real, created, st)


def close_handle(handle: WriteHandle) -> None:
    """Release a `WriteHandle`'s fd. Idempotent."""
    if handle.fd >= 0:
        os.close(handle.fd)
        handle.fd = -1


def open_confined_read(path: str) -> int:
    """Open `path` for READING, inside the root, with the same check-to-syscall
    discipline as `open_confined_write` (issue #3587) — the read counterpart a
    host extern needs so it never has to call the private `_split`/
    `_open_dirfd` itself.

    Same walk, read flavour: resolve (family 1), walk to the parent through
    directory fds with `O_NOFOLLOW` (no intermediate directory can be swapped
    for a symlink after the check), then open the leaf with
    `O_RDONLY | O_NOFOLLOW | O_NONBLOCK` (the leaf itself cannot be swapped in
    the remaining window), and only THEN `fstat` the fd. A symlink at any
    component is refused, never followed; nothing is written, so a refusal
    leaves the target byte-identical.

    Returns the open read fd; the caller `fstat`s it if it needs a regular
    file and closes it when done. Refusals mirror the write path:
    `EOUTSIDE` (outside the root, or a component changed under the check),
    `ENOENT` (missing parent, or missing leaf), `ENOTFILE` (not a regular
    file)."""
    real = resolve_within(path)
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError("ENOENT", "parent directory does not exist", real) from None
    except ConfinementError:
        raise
    except OSError as exc:
        raise ConfinementError(
            "EOUTSIDE",
            f"the path to the read target changed under the confinement check "
            f"({exc.strerror})",
            real,
        ) from None
    try:
        fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dirfd)
    except FileNotFoundError:
        raise FsOpError("ENOENT", "read target does not exist", real) from None
    except IsADirectoryError:
        raise FsOpError(
            "ENOTFILE", "read target exists and is not a regular file", real) from None
    except OSError as exc:
        # ELOOP: the leaf is a symlink now, though `resolve_within` saw a real
        # file — the swapped-leaf race, refused, never followed.
        raise ConfinementError(
            "EOUTSIDE",
            f"the read target changed under the confinement check "
            f"({exc.strerror})",
            real,
        ) from None
    finally:
        os.close(dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsOpError(
                "ENOTFILE", "read target exists and is not a regular file", real)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _leaf_is_handle(handle: WriteHandle) -> bool:
    """Does `handle.real` still name the very inode `handle.fd` holds?

    Answered through the same directory-fd walk the mutations use and with
    `follow_symlinks=False`, so neither a swapped component nor a symlink
    planted at the leaf can make a different inode answer yes. `False` for a
    vanished leaf, a replaced one, or a walk that no longer reaches the parent:
    every "the name and the fd have parted" case, which is exactly what both
    callers need to know."""
    parent, leaf = _split(handle.real)
    try:
        dirfd = _open_dirfd(parent)
    except OSError:
        return False
    try:
        st = os.stat(leaf, dir_fd=dirfd, follow_symlinks=False)
    except OSError:
        return False
    finally:
        os.close(dirfd)
    cur = os.fstat(handle.fd)
    return (st.st_dev, st.st_ino) == (cur.st_dev, cur.st_ino)


def confirm_landed(handle: WriteHandle) -> None:
    """Refuse the write unless `handle.real` still names the inode that was
    written (roadmap 431(b); the "a write never lies" section above).

    Confinement is not in question here, the bytes went through a verified fd
    and reached the inode the check admitted, inside the root, whatever the name
    did afterwards. The question is whether the WITNESS is true. A competing
    writer that unlinks the leaf mid-call leaves that inode an orphan, and
    reporting `Ok` then claims a mutation at a path that does not hold it: the
    discharge descriptor enumerates a write nobody can see, and the registered
    undo would restore a preimage over a forward change that never became
    visible. So a parted name is `ERACE`, and `Err` registers no inverse."""
    if not _leaf_is_handle(handle):
        raise FsOpError(
            "ERACE",
            "the write target was removed or replaced by a concurrent writer "
            "while the write was in flight, so this path does not hold the "
            "bytes written; nothing outside the session workspace root was "
            "reached and no undo was registered. Retry the write, or serialize "
            "with the other writer before retrying",
            handle.real,
        )


# ---------------------------------------------------------------------------
# original native write receipts + expected-before guards (issue #523)
# ---------------------------------------------------------------------------
# OPT-IN and NOT YET WIRED. No `@py` body in `stdlib/fs.rvl` calls anything
# below, so legacy execution is byte-for-byte unchanged (issue #523 requirement
# 7) and no public fs.rvl API name is committed here — issue #523 asks that the
# public surface be chosen only after the contract is mapped onto #500/#498
# (docs/design/478-native-write-receipts.md). These helpers are the smallest
# tractable piece the host genuinely cannot do for itself: they read facts from
# the ORIGINAL held descriptor `open_confined_write` verified, so a same-bytes
# inode swap performed before the first host observation cannot supply the
# receipt's identity. When a future opt-in witnessed variant wires them in, they
# join `PATH_FAMILIES` and gain the table-driven totality the rest of family 4
# has; until then they raise `FsOpError` directly and are unit-tested against
# this module (tests/test_fs_write_receipts.py).

#: The receipt fields an expectation may pin. Identity (`dev`, `ino`) and `size`
#: come from the fstat of the held fd with no extra syscall; `digest` is a
#: content hash read back through that same fd.
RECEIPT_FIELDS: tuple[str, ...] = ("dev", "ino", "size", "digest")


def _digest_held(handle: WriteHandle) -> str:
    """A SHA-256 of the held target's current bytes, read THROUGH `handle.fd`.

    Reading through the fd rather than reopening the name is the whole point
    (issue #523 requirement 4: "Reopening a path after the operation is not
    original-handle evidence"): the bytes hashed are the ones on the very inode
    the containment/type/link-count check admitted, so a name swapped underneath
    the check cannot divert the hash to some other file. Called before
    `write_through` truncates, so it observes the original content."""
    h = hashlib.sha256()
    offset = 0
    while True:
        chunk = os.pread(handle.fd, 1 << 20, offset)
        if not chunk:
            break
        offset += len(chunk)
        h.update(chunk)
    return "sha256:" + h.hexdigest()


def original_receipt(handle: WriteHandle, digest: bool = True) -> dict:
    """Facts captured from the ORIGINAL held target descriptor (issue #523
    requirement 4), as WAL-serializable data suitable for binding to an effect
    entry / witness.

    `dev`/`ino`/`size`/`mode`/`mtime_ns` are the fstat the handle captured at
    open, before any byte was written; `digest` (when requested) is read back
    through the held fd. Every field is derived from the held descriptor, never
    from a reopened path, so a receipt bound here names the inode that actually
    participated in the native write. `created` is carried through so a receipt
    for an absent-required create (`size == 0`, a fresh `ino`) is distinguishable
    from one for an existing-required overwrite."""
    fact = {
        "dev": handle.dev,
        "ino": handle.ino,
        "size": handle.size,
        "mode": handle.mode,
        "mtime_ns": handle.mtime_ns,
        "created": handle.created,
    }
    if digest:
        fact["digest"] = _digest_held(handle)
    return fact


def expect_existing(handle: WriteHandle, expected: dict) -> None:
    """Refuse the write unless the ORIGINAL held descriptor matches the caller's
    explicit expected facts, BEFORE any content mutation (issue #523 requirement
    1 + 2).

    `expected` names any non-empty subset of `RECEIPT_FIELDS`: `dev`/`ino` pin
    the target's identity, `size` its original length, `digest` its original
    content. Each named field is compared against the held descriptor (identity
    and size from the captured fstat, `digest` read through the held fd). A
    mismatch is `EEXPECT` — the target drifted from what the caller recorded, so
    the guarded write is refused with the target still byte-identical (the open
    does not truncate).

    An `expected` with none of `RECEIPT_FIELDS` is itself `EINVAL`: an
    expected-existing check with no facts would silently adopt whatever state is
    observed as the expectation, which requirement 1 forbids ("Never silently
    adopt newly observed state as the expectation")."""
    named = [k for k in RECEIPT_FIELDS if k in expected]
    if not named:
        raise FsOpError(
            "EINVAL",
            "an expected-existing guard needs at least one recorded fact to "
            f"check against (one of {', '.join(RECEIPT_FIELDS)}); an empty "
            "expectation would adopt the observed state as its own expectation",
            handle.real,
        )
    actual = {"dev": handle.dev, "ino": handle.ino, "size": handle.size}
    drift = []
    for key in ("dev", "ino", "size"):
        if key in expected and expected[key] != actual[key]:
            drift.append((key, expected[key], actual[key]))
    if "digest" in expected:
        cur = _digest_held(handle)
        if expected["digest"] != cur:
            drift.append(("digest", expected["digest"], cur))
    if drift:
        detail = "; ".join(
            f"{k}: expected {e!r}, held descriptor has {a!r}" for k, e, a in drift)
        raise FsOpError(
            "EEXPECT",
            "the write target does not match the expected-before facts the "
            f"caller recorded ({detail}). The target drifted since it was "
            "recorded, so the guarded write is refused and the target is "
            "unchanged; re-record the expectation against the current target, "
            "or serialize with the other writer, before retrying",
            handle.real,
        )


# ---------------------------------------------------------------------------
# issue #623: bind the original receipt + preimage facts to the witness that
# rides the effect entry / WAL, so the witnessed teardown machinery and the
# verdict/snapshot APIs consume the ORIGINAL held-target identity rather than a
# fact reconstructed by reopening the name afterwards.
#
# The direct `revl.fs.write` shim (#606) already captures the receipt for its
# own return value; what it does NOT do is emit those facts ONTO the witness the
# transactional entry carries, so nothing downstream can tell which inode
# actually participated. `witnessed_write_record` produces the WAL-serializable
# witness that carries them, versioned so an unsupported reader refuses a record
# it cannot interpret (issue #523 requirement 7 carried onto the receipt).
# ---------------------------------------------------------------------------

#: Version of the bound-receipt witness SHAPE, independent of the package and of
#: `WRITE_RECEIPT_API_VERSION` (the public return shape). A consumer that reads a
#: witness whose `version` it does not recognise must refuse it — a durable
#: witness outlives the process that wrote it (`revl recover`), so a newer record
#: replayed by an older install is refused rather than silently misread.
WITNESS_RECEIPT_VERSION = 1

#: The four call outcomes a witnessed-write inventory distinguishes (issue #623:
#: "distinguish prior success, failed, unknown and unattempted calls"). A durable
#: mutation that landed is ``success``; a call that ran and was refused/failed
#: without mutating is ``failed``; a call whose landing could not be determined
#: (an error after the mutation, before confirmation) is ``unknown``; a call in a
#: batch that a prior failure prevented from ever running is ``unattempted``.
OUTCOME_SUCCESS = "success"
OUTCOME_FAILED = "failed"
OUTCOME_UNKNOWN = "unknown"
OUTCOME_UNATTEMPTED = "unattempted"
CALL_OUTCOMES: tuple[str, ...] = (
    OUTCOME_SUCCESS, OUTCOME_FAILED, OUTCOME_UNKNOWN, OUTCOME_UNATTEMPTED)

#: Bound on how many writes one guarded witnessed batch may retain and enumerate
#: (issue #523 requirement 6: bounded retained handles/writes/history). A batch
#: past this cap is refused BEFORE the first mutation, so a pathological caller
#: cannot force the host to retain an unbounded inventory of witnesses/preimages.
MAX_WITNESS_BATCH_WRITES = 1024


def witnessed_write_record(handle: WriteHandle, contents: str, receipt: dict,
                           *, outcome: str = OUTCOME_SUCCESS) -> dict:
    """The WAL-serializable witness for a GUARDED witnessed write, binding the
    original held-target facts + preimage to the effect entry (issue #623).

    A superset of the legacy `WriteWitness` (`path`/`preimage`/`created`, which
    `restore` still reads unchanged) with the original receipt attached, so the
    transactional entry the accumulator holds — and therefore the WAL discharge
    descriptor, the `witness_snapshot` and the verdict review token, all of which
    read `entry.witness` — bind the ORIGINAL inode identity captured before the
    truncate, not a name reopened afterward. `outcome` records how the call
    ended (`success` for a landed mutation); a non-success record carries no
    inverse.

    `receipt` MUST be the `original_receipt` captured from THIS handle BEFORE
    `write_through` truncated it — the caller captures it in the same guarded
    call, so a stale or reconstructed receipt cannot be substituted (issue #623:
    "copied/stale owner-fact refusal"). Passing it in rather than re-reading the
    fd here is deliberate: after the truncate the held fd holds the NEW bytes, so
    re-deriving the digest here would bind the post-write content, not the
    original preimage identity the receipt is supposed to name."""
    if outcome not in CALL_OUTCOMES:
        raise FsOpError(
            "EINVAL",
            f"outcome must be one of {', '.join(CALL_OUTCOMES)}, not "
            f"{outcome!r}",
            handle.real,
        )
    return {
        # legacy WriteWitness fields, byte-identical so `restore` is unchanged
        "path": handle.real,
        "preimage": handle.preimage,
        "created": handle.created,
        # issue #1016: the preimage sidecar's captured identity, so the inverse
        # can prove the snapshot it installs is the snapshot that was taken.
        # Carried here too, not only on the plain witnessed `write`, so the
        # guarded surface's inverse gets the same check.
        "capture": handle.capture,
        # issue #623: the original held-target receipt, bound to the entry
        "receipt": dict(receipt),
        "new_digest": "sha256:" + hashlib.sha256(
            contents.encode("utf-8")).hexdigest(),
        "outcome": outcome,
        "version": WITNESS_RECEIPT_VERSION,
    }


def refuse_unknown_receipt_version(witness) -> None:
    """Refuse a bound-receipt witness whose `version` this install does not
    understand (issue #623: durable version refusal).

    A witness with no `version` is a LEGACY `WriteWitness` and is accepted (the
    opt-out path): only a record that explicitly declares a receipt version is
    version-checked, so wiring the guarded surface in does not reject the plain
    witnessed `write` bodies. A declared version this install cannot read is
    `EVERSION` — never silently reinterpreted."""
    if not isinstance(witness, dict) or "version" not in witness:
        return
    v = witness["version"]
    if v != WITNESS_RECEIPT_VERSION:
        raise FsOpError(
            "EVERSION",
            f"witness receipt version {v!r} is not readable by this install "
            f"(supports {WITNESS_RECEIPT_VERSION}); refusing rather than "
            "reinterpreting a durable record written by another version",
            (witness.get("path") if isinstance(witness, dict) else "") or "",
        )


def read_bound_receipt(witness):
    """The original held-target receipt bound onto a witness by
    `witnessed_write_record`, or `None` for a legacy witness that carries none.

    This is the supported reader a verdict/inspection consumer uses to reach the
    ORIGINAL facts, so it never rebuilds a parallel inventory from the path.
    Version-checked first, so a record from an unreadable version is refused
    rather than mis-parsed."""
    refuse_unknown_receipt_version(witness)
    if isinstance(witness, dict):
        return witness.get("receipt")
    return None


def witness_outcome(witness) -> str:
    """The recorded call outcome of a witness (issue #623). A legacy witness with
    no outcome reads as `success` — it only ever exists on the `Ok` branch, so a
    landed legacy mutation is a success by construction."""
    if isinstance(witness, dict):
        return witness.get("outcome", OUTCOME_SUCCESS)
    return OUTCOME_SUCCESS


def check_witness_batch_bound(count: int) -> None:
    """Refuse a guarded witnessed batch larger than `MAX_WITNESS_BATCH_WRITES`
    (issue #523 requirement 6), BEFORE any mutation runs, so an oversized batch
    never retains a single preimage/handle."""
    if count > MAX_WITNESS_BATCH_WRITES:
        raise FsOpError(
            "EBOUNDS",
            f"a guarded witnessed batch is bounded to {MAX_WITNESS_BATCH_WRITES} "
            f"writes; {count} were requested — split the batch",
            "",
        )


def discard_write(handle: WriteHandle) -> None:
    """Abandon a write that failed after the open: remove the preimage sidecar
    it snapshotted, and, if the open CREATED the target and the name still
    holds that very inode, remove the target again.

    A forward op that returns `Err` registers no inverse (Ok-conditional
    registration, item 243), so anything the failed attempt left behind would be
    residue nothing enumerates. An existing target is left alone — the open does
    not truncate, so it still holds its original bytes.

    The inode check on the created branch is not decoration. Removing BY NAME
    after a lost race (item 431(b)) would delete whatever the competing writer
    put at that name, which is neither ours to remove nor residue of ours: the
    file we created is by then an unlinked orphan that vanishes when the fd
    closes."""
    if handle.preimage:
        remove_confined(handle.preimage)
        handle.preimage = ""
    if handle.created and _leaf_is_handle(handle):
        remove_confined(handle.real)


def write_through(handle: WriteHandle, contents: str) -> None:
    """Truncate and write `contents` THROUGH the verified fd — never by name, so
    the bytes reach the inode `open_confined_write` admitted and no other."""
    os.ftruncate(handle.fd, 0)
    os.lseek(handle.fd, 0, os.SEEK_SET)
    data = contents.encode("utf-8")
    while data:
        data = data[os.write(handle.fd, data):]


def _clone_from_fd(src_fd: int, dst_dirfd: int, dst_leaf: str) -> bool:
    """Try APFS `fclonefileat()`: a CoW clone of an OPEN fd into a directory fd.

    The fd-and-dirfd form is what keeps the cheap snapshot without reopening the
    source by name — the clone is taken from the very fd whose containment,
    type and link count were verified. Returns False on any failure (non-APFS
    volume, other platform, missing symbol) so correctness never depends on
    CoW."""
    if os.uname().sysname != "Darwin":
        return False
    try:
        import ctypes
        import ctypes.util

        libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
        fclonefileat = libc.fclonefileat
        fclonefileat.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_char_p,
                                 ctypes.c_uint32]
        fclonefileat.restype = ctypes.c_int
        return fclonefileat(src_fd, dst_dirfd, os.fsencode(dst_leaf), 0) == 0
    except Exception:
        return False


#: The sidecar facts captured at snapshot time and re-checked by the inverse
#: (issue #1016). Deliberately the identity tuple `finalize_committed_sidecar`
#: already pins on the COMMIT path, rather than a second vocabulary: `dev`/`ino`
#: name the inode (what a same-bytes replacement cannot forge), `nlink` is the
#: hardlink control the forward path spells `EMULTILINK`, `mode`/`size` the
#: shape, and `mtime_ns`/`ctime_ns` the modification stamps. A write to the
#: snapshot bumps `ctime_ns`, and unlike `mtime_ns` an unprivileged writer
#: cannot set it back with `utimes`, so it catches an IN-PLACE rewrite whenever
#: the inode timestamp clock has ticked since the capture. It does NOT catch one
#: that lands inside the same tick: on a filesystem whose inode clock is coarse
#: relative to the tamper window all seven fields stay equal (issue #2647). That
#: is why the snapshot capture also records the sidecar's content digest, which
#: does not depend on clock resolution.
SIDECAR_CAPTURE_FIELDS: tuple[str, ...] = (
    "dev", "ino", "mode", "nlink", "size", "mtime_ns", "ctime_ns")

#: The capture key holding the sha256 of the sidecar's bytes (issue #2647).
#: Not a member of `SIDECAR_CAPTURE_FIELDS`, which are stat fields every path
#: compares the same way: `install_captured_sidecar` reads the bytes through
#: the fd it stat'd, so both of its checks compare this key.
#: `install_parked_sidecar` compares it through `_refuse_drifted_digest` on
#: both of its passes. A capture recorded before the key existed has no
#: `sha256` and stays stat-only, so an older WAL still restores.
#: `park_captured_sidecar` records the key when the parked inode is a regular
#: file it can open for reading; a parked directory or a file whose mode
#: denies read carries none and stays stat-only, because `rm` honestly parks
#: those.
SIDECAR_DIGEST_FIELD = "sha256"

#: The subset that survives the install itself. `replace_confined` is a rename,
#: and a rename bumps the inode's `ctime`, so the post-install re-check compares
#: everything BUT `ctime_ns` — comparing it would refuse every honest restore.
INSTALLED_CAPTURE_FIELDS: tuple[str, ...] = tuple(
    f for f in SIDECAR_CAPTURE_FIELDS if f != "ctime_ns")


def _capture_of(st) -> dict:
    """The captured identity of one sidecar inode, as WAL-serializable data.

    Stat only. The content digest the snapshot also records is added by
    `_capture_open_sidecar`, the one helper that holds the sidecar's bytes
    open."""
    return {"dev": st.st_dev, "ino": st.st_ino, "mode": st.st_mode,
            "nlink": st.st_nlink, "size": st.st_size,
            "mtime_ns": st.st_mtime_ns, "ctime_ns": st.st_ctime_ns}


def _sha256_of_fd(fd: int) -> str:
    """The sha256 of the bytes readable from `fd`, from its current offset.
    One full read; the callers that use it just opened the fd, so that is the
    whole file."""
    digest = hashlib.sha256()
    while chunk := os.read(fd, 1 << 20):
        digest.update(chunk)
    return digest.hexdigest()


def _capture_open_sidecar(fd: int) -> dict:
    """`_capture_of` an already-open sidecar `fd`, plus the sha256 of its bytes
    from offset 0 (issue #2647).

    Shared by `_capture_sidecar` and the portable copy path in
    `snapshot_preimage`, which still holds the `out` fd that wrote the sidecar.
    Capturing through that fd matters: the copy has just been `fchmod`ed to the
    TARGET's mode, so reopening it by name fails `EACCES` when that mode denies
    the owner read bit even though the process could read the target through a
    group bit or an ACL. Rewinding first makes the digest name the whole file,
    not the zero bytes past the write offset."""
    os.lseek(fd, 0, os.SEEK_SET)
    capture = _capture_of(os.fstat(fd))
    capture[SIDECAR_DIGEST_FIELD] = _sha256_of_fd(fd)
    return capture


def _capture_sidecar(dirfd: int, leaf: str) -> dict:
    """`_capture_of` the sidecar `leaf` inside the already-verified `dirfd`,
    plus the sha256 of its contents (issue #2647).

    Opened `O_NOFOLLOW` and fstat'd through the fd, never stat'd by name, for
    the same reason the forward path holds its target fd: a name re-walked at
    the syscall is a name a competing writer can swap first. The bytes are read
    through that same fd, so the digest names the inode whose identity the stat
    fields recorded, not a name that may have been swapped since."""
    fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK, dir_fd=dirfd)
    try:
        return _capture_open_sidecar(fd)
    finally:
        os.close(fd)


def snapshot_preimage(handle: WriteHandle) -> str:
    """Snapshot the open target into a fresh preimage sidecar, and return the
    sidecar's path (the witness's `preimage`).

    The source is the verified fd, not a name, so the snapshot cannot be raced
    into copying some other file; the destination is a guarded sidecar path
    (family 2) created through the preimage directory's own fd with
    `O_CREAT|O_EXCL`. The APFS clone is attempted first (`fclonefileat`, O(1)
    until the subsequent write diverges the two), with a portable `pread`/write
    copy as the fallback; the fallback restores the original mode and mtime so a
    restored preimage is not silently re-permissioned.

    A snapshot that cannot be taken is an `ESNAPSHOT` refusal, never a raise: a
    write with no preimage is not reversible, so the honest outcome is to refuse
    before a byte is written rather than to let an `OSError` escape the body
    (item 422 F6) or to write irreversibly. The sidecar's name is recorded on the
    handle BEFORE the capture is attempted, so `discard_write` removes it when
    this snapshot refuses after the file was created as well as when a LATER
    step refuses; the capture itself goes through the fd that holds the bytes,
    never a reopen after `fchmod` to the target's mode."""
    directory = preimage_dir()
    dst = fresh_sidecar(directory, "pre")
    # Record the name before anything is created under it. A failure between
    # the create and the capture (EIO, or an EACCES reopen in an older
    # implementation) is an ESNAPSHOT, and without this the sidecar would be
    # residue nothing enumerates. The name can exist before the file does;
    # `remove_confined` treats a missing leaf as a no-op.
    handle.preimage = dst
    dst_leaf = os.path.basename(dst)
    try:
        dirfd = _open_dirfd(directory)
        try:
            if not _clone_from_fd(handle.fd, dirfd, dst_leaf):
                # O_RDWR, not O_WRONLY: `_capture_open_sidecar` below hashes the
                # bytes through this same fd, and reading a write-only fd is
                # EBADF (issue #2647). The leaf is created 0o600 and the access
                # mode is fixed at open, so the later `fchmod` to the target's
                # mode cannot revoke the read this open was granted.
                out = os.open(dst_leaf, os.O_RDWR | os.O_CREAT | os.O_EXCL,
                              0o600, dir_fd=dirfd)
                try:
                    offset = 0
                    while True:
                        chunk = os.pread(handle.fd, 1 << 20, offset)
                        if not chunk:
                            break
                        offset += len(chunk)
                        while chunk:
                            chunk = chunk[os.write(out, chunk):]
                    os.fchmod(out, handle.mode)
                    os.utime(out, ns=(handle.atime_ns, handle.mtime_ns))
                    # Capture the snapshot's own identity LAST, after the copy
                    # and the mode/mtime restoration above, so what is recorded
                    # is the sidecar as it is left behind (issue #1016). Read it
                    # through the fd still open, not by reopening after the
                    # `fchmod`: the target's mode may deny the owner read bit
                    # while the process read the target through a group bit or
                    # an ACL, and a reopen would refuse a snapshot the write
                    # could take.
                    capture = _capture_open_sidecar(out)
                finally:
                    os.close(out)
            else:
                capture = _capture_sidecar(dirfd, dst_leaf)
            handle.capture = capture
        finally:
            os.close(dirfd)
    except OSError as exc:
        raise FsOpError(
            "ESNAPSHOT",
            f"could not snapshot the write target's preimage "
            f"({exc.strerror or exc}), so the write would not be reversible "
            f"and was refused before any byte was written; retry, or write to "
            f"a path no other writer is racing",
            handle.real,
        ) from None
    return dst


def replace_confined(src_real: str, dst_real: str) -> None:
    """`os.replace(src, dst)` performed through both parents' directory fds.

    Both endpoints must already have come from a family 1-3 guard; this
    re-establishes them as fds so the rename cannot be redirected by a
    component swapped after the check. A missing source is `ENOENT` (the caller
    decides whether that is an error or an idempotent replay)."""
    src_parent, src_leaf = _split(src_real)
    dst_parent, dst_leaf = _split(dst_real)
    try:
        src_dirfd = _open_dirfd(src_parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError("ENOENT", "no such file", src_real) from None
    try:
        try:
            dst_dirfd = _open_dirfd(dst_parent)
        except (FileNotFoundError, NotADirectoryError):
            raise FsOpError(
                "ENOENT", "parent directory does not exist", dst_real) from None
        try:
            os.replace(src_leaf, dst_leaf,
                       src_dir_fd=src_dirfd, dst_dir_fd=dst_dirfd)
        except FileNotFoundError:
            raise FsOpError("ENOENT", "no such file", src_real) from None
        finally:
            os.close(dst_dirfd)
    finally:
        os.close(src_dirfd)


def _unreadable_identity(what: str, exc: OSError, real: str) -> FsOpError:
    """The `EIDENTITY` refusal for a sidecar whose bytes this process cannot
    read (issue #2647 review).

    An `EACCES` or `EIO` from the open or the read used to escape `_checked_stat`
    as a raw `OSError`, which the guard totality wrapper turned into an
    `FsOpError` carrying the errno (`EACCES`) rather than the identity code the
    inverse contract names. A file that cannot be read cannot be shown to be the
    captured one, so it is drift: fail closed, as `restore-residue`."""
    return FsOpError(
        "EIDENTITY",
        f"the {what} could not be read ({exc.strerror or exc}), so the "
        "reversal cannot be shown to install what was captured; the reversal "
        "was refused rather than install a file that is not the captured "
        "preimage",
        real)


def _checked_stat(real: str, what: str, *, digest: bool = False,
                  capture=None, fields: tuple[str, ...] = (),
                  sentence: str = "",
                  noun: str = "the captured preimage"):
    """`fstat` of `real` taken through its parent's directory fd on an
    `O_NOFOLLOW` open, refusing anything that is not a regular single-linked
    file.

    The two refusals are the ones the forward path already spells: a sidecar
    that is not a regular file is outside what the reversal machinery produced
    (`finalize_committed_sidecar` answers `EOUTSIDE` for the same case), and a
    multiply-linked one is the hardlink control `open_confined_write` answers
    with `EMULTILINK` — an inode reachable by a second name is an inode another
    writer keeps a handle on after the rename.

    With `capture`, the captured identity is compared against `fields` as soon
    as the fstat is taken and BEFORE any bytes are read, so a replacement that
    already differs on inode, size or a stamp is refused without paying for the
    read: a huge or sparse replacement would otherwise make the refuser do
    whatever work the replacer chose. Only a sidecar that still matches on stat
    is read for its digest, which is then compared as well.

    With `digest`, the bytes are read through that SAME fd and their sha256 is
    returned with the stat, as `(stat, hexdigest)`. That is the check that does
    not depend on an inode timestamp tick: a same-size in-place rewrite inside
    one tick leaves every stat field above equal (issue #2647), so the restore
    path reads the contents as well. One full read, taken after the type,
    link-count and stat-identity refusals and through the fd whose identity was
    just verified. An open or read this process cannot complete (`EACCES`,
    `EIO`) is `EIDENTITY`, not a raw `OSError`."""
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError(
            "ERACE", f"the {what}'s directory disappeared mid-inverse", real) from None
    try:
        try:
            fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                         dir_fd=dirfd)
        except FileNotFoundError:
            raise FsOpError(
                "ERACE", f"the {what} disappeared mid-inverse, so the reversal "
                "cannot be shown to have installed what was captured",
                real) from None
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR):
                raise ConfinementError(
                    "EOUTSIDE", f"the {what} may not be a symlink", real) from None
            raise _unreadable_identity(what, exc, real) from None
        try:
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise ConfinementError(
                        "EOUTSIDE", f"the {what} must be a regular file", real)
                if st.st_nlink != 1:
                    raise FsOpError(
                        "EMULTILINK", f"the {what} is linked from a second name "
                        f"({st.st_nlink} links), so installing it would hand a "
                        "live alias to whoever holds the other name", real)
                if capture is not None:
                    _refuse_drifted_identity(
                        st, capture, fields, real, sentence, noun=noun)
                content_digest = _sha256_of_fd(fd) if digest else None
                if capture is not None:
                    _refuse_drifted_identity(
                        st, capture, fields, real, sentence, noun=noun,
                        digest=content_digest)
            except OSError as exc:
                raise _unreadable_identity(what, exc, real) from None
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)
    if digest:
        return st, content_digest
    return st


def install_captured_sidecar(src_real: str, dst_real: str, capture) -> None:
    """Install an inverse's sidecar over its target, but only while the sidecar
    is still demonstrably the file that was captured (issue #1016).

    The inverse path's member of the same family as the forward path's write
    receipts (`original_receipt` / `expect_existing`, issue #523) and its
    post-write `confirm_landed` (item 431(b)). Those bind what a write LANDED
    on; nothing bound what a restore INSTALLS. A snapshot sits in the preimage
    directory for the whole life of the activation, and `resolve_sidecar` proves
    only that a path names a sidecar slot this workspace owns — not that the
    file in that slot is still the snapshot that was taken. So a same-UID writer
    could rewrite it, swap it for another inode, or hardlink it out, and the
    inverse would install the result and report a clean reversal.

    Checks on the way in and again on the way out:

    * the sidecar is a regular file (`EOUTSIDE` otherwise),
    * its link count is 1 (`EMULTILINK` otherwise, the same control the forward
      `open_confined_write` applies to its target),
    * its captured identity is unchanged (`EIDENTITY` otherwise) — `(dev, ino)`
      catches a swap, `mode` catches a re-permissioning, and `size`/`mtime_ns`/
      `ctime_ns` catch an in-place rewrite as soon as the inode timestamp clock
      has ticked,
    * and the sha256 of its contents still matches the one recorded at
      snapshot (`EIDENTITY` otherwise), compared on the way in and again on the
      installed result. The stat stamps are not enough: a same-size rewrite
      inside a single inode timestamp tick leaves all seven fields equal, so on
      a coarse clock the sidecar could be rewritten and installed while every
      stat comparison passed (issue #2647). The digest does not depend on clock
      resolution, and the bytes are read through the same fd the stat came
      from. A recorded digest that is not exactly 64 lowercase hex characters
      is a corrupt capture, refused as `EIDENTITY` rather than silently
      compared stat-only, and a sidecar whose bytes cannot be read (`EACCES`,
      `EIO`) is `EIDENTITY` too, because an identity that cannot be checked is
      drift.

    The stat comparison runs on the fstat BEFORE the digest read, so a
    replacement that already differs on inode or size is refused without
    reading it: a sidecar can be made huge or sparse, and the refuser should
    not do whatever work the replacer chose.

    The check runs again on the INSTALLED result, because the rename itself is
    by name: re-checking afterwards is what closes the window between the first
    check and the syscall, the same way `confirm_landed` re-establishes the
    forward write's identity rather than trusting the pre-syscall check. The
    post-install comparison drops `ctime_ns`, which the rename legitimately
    bumps (`INSTALLED_CAPTURE_FIELDS`), but compares the digest again: the
    window that pass exists for is exactly a rewrite between the first read and
    the rename, so the installed bytes are read and hashed once more. One extra
    full read at snapshot, one on the way in and one on the installed result are
    the whole cost.

    A refusal RAISES, so the teardown loop records it as `restore-residue`
    against the crossing it was reverting — the outcome item 243 rule 6 already
    defines for an inverse that cannot complete. The failure direction is
    deliberate: a sidecar that cannot be shown to be the captured one is
    reported as residue rather than silently installed over the target.

    `capture` is the witness's recorded `snapshot_preimage` capture. A witness
    that carries none (a durable record written before this check existed) still
    gets the two caller-independent checks; there is nothing to compare it
    against, and refusing every such replay would strand a recoverable WAL. A
    capture recorded before the digest existed likewise has no `sha256` and is
    compared stat-only, so an older WAL still restores."""
    _checked_stat(
        src_real, "preimage sidecar", digest=True, capture=capture,
        fields=SIDECAR_CAPTURE_FIELDS,
        sentence="the preimage sidecar changed since it was captured")
    replace_confined(src_real, dst_real)
    _checked_stat(
        dst_real, "restored target", digest=True, capture=capture,
        fields=INSTALLED_CAPTURE_FIELDS,
        sentence="the restored target is not the captured preimage")


def _refuse_drifted_identity(st, capture, fields: tuple[str, ...], real: str,
                             sentence: str,
                             noun: str = "the captured preimage",
                             digest: str | None = None) -> None:
    """Compare `st` against a recorded `capture` over `fields`, or do nothing
    when the witness recorded none. Named separately so the two stages of
    `install_captured_sidecar` state the same comparison twice rather than
    inlining two subtly different ones, and shared with the `unrm` side
    (`install_parked_sidecar`, issue #1038) so both inverses compare one way.
    `noun` names what the file failed to be, which is the only thing that
    differs between the preimage sidecar and the garbage one.

    `digest` is the sha256 the caller read through the fd it stat'd, compared
    against the capture's `sha256`. A capture that CARRIES the key must carry
    exactly 64 lowercase hex characters: a present null, number, list or
    malformed string is a corrupt record, refused as `EIDENTITY` rather than
    silently degraded to stat-only, because that would drop the one check that
    does not depend on the clock. A capture with no key at all is a legacy
    record (or an `unrm` capture of a directory or of a file whose mode denies
    read) and stays stat-only so an older WAL still restores. The `unrm` call
    passes no digest here; `_refuse_drifted_digest` compares the parked bytes
    instead."""
    if not isinstance(capture, dict) or not capture:
        return
    observed = _capture_of(st)
    drifted = sorted(f for f in fields
                     if f in capture and capture[f] != observed[f])
    if SIDECAR_DIGEST_FIELD in capture:
        expected_digest = capture[SIDECAR_DIGEST_FIELD]
        if (not isinstance(expected_digest, str)
                or re.fullmatch(r"[0-9a-f]{64}", expected_digest) is None):
            raise FsOpError(
                "EIDENTITY",
                f"{sentence} (the recorded {SIDECAR_DIGEST_FIELD} is not 64 "
                "lowercase hex, so the capture is malformed); the reversal was "
                f"refused rather than install a file that is not {noun}",
                real)
        if digest is not None and digest != expected_digest:
            drifted = sorted(drifted + [SIDECAR_DIGEST_FIELD])
    if drifted:
        raise FsOpError(
            "EIDENTITY",
            f"{sentence} ({', '.join(drifted)} differ); the reversal was "
            f"refused rather than install a file that is not {noun}",
            real)


def _parked_stat(real: str, what: str):
    """`lstat` of `real` taken through its parent's directory fd, refusing a
    symlink. The `unrm` peer of `_checked_stat` (issue #1038).

    `_checked_stat` asserts two constants about the preimage sidecar, that it is
    a regular file and that it has one link, because `snapshot_preimage` created
    that file and knows what it made. The garbage sidecar is not that: it is the
    CALLER's own file, moved into the slot by a rename, so `rm` parks a
    directory as readily as a file, parks a file that already carried a second
    hardlink, and parks a file whose mode denies read. Those facts are recorded
    by `park_captured_sidecar` and checked against the record in
    `_refuse_substituted_kind`; asserting them as constants here would refuse an
    honest reversal, which is over-refusal rather than hardening.

    One statement IS constant: `rm` never parks a symlink, because
    `resolve_within` realpaths the leaf before the rename. So a symlink in the
    slot is a substitution, and it gets the `EOUTSIDE` the preimage side answers
    for the same case.

    The stat is an `lstat` through the already-walked directory fd rather than
    an `fstat` on an `O_RDONLY` open, for the permission reason above: opening a
    write-only file to check it would refuse a reversal `rm` accepted. The
    parent chain is still walked one `O_NOFOLLOW` component at a time and the
    leaf is not followed, so no link on the path is traversed."""
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError(
            "ERACE", f"the {what}'s directory disappeared mid-inverse",
            real) from None
    try:
        try:
            st = os.stat(leaf, dir_fd=dirfd, follow_symlinks=False)
        except FileNotFoundError:
            raise FsOpError(
                "ERACE", f"the {what} disappeared mid-inverse, so the reversal "
                "cannot be shown to have installed what was captured",
                real) from None
    finally:
        os.close(dirfd)
    if stat.S_ISLNK(st.st_mode):
        raise ConfinementError(
            "EOUTSIDE", f"the {what} may not be a symlink", real)
    return st


def _parked_digest(real: str, what: str) -> str | None:
    """The SHA-256 of a parked inode's bytes as bare lowercase hex, or `None`
    when the inode cannot be opened for reading (issue #2650).

    Read through the parent's directory fd, never a re-walked path string, and
    opened `O_NOFOLLOW` on the leaf, for the same reason `_parked_stat` uses
    `lstat` there: `rm` parks the caller's own file, so the leaf may be a
    directory, a file that already carried a second link, or a file whose mode
    denies read, and only a regular file this process can open `O_RDONLY` gets
    a digest. A non-regular inode or an open/read refusal is `None`. The bytes
    are read with `pread` from offset 0, like `_digest_held`, so the hash does
    not disturb the descriptor's offset.

    The two callers read `None` differently and deliberately. `park` records a
    stat-only capture only when the parked inode is not a readable regular
    file, because refusing an honest `rm` of a directory or of a write-only
    file is over-refusal; a readable regular file is digested, and a second
    link does not stop it being one, so a hardlinked parked file is digested
    and compared too. `install` fails closed, because a capture that RECORDED
    a digest says the file was readable when it was parked, so not being able
    to re-read it now is drift, never a reason to fall back to the stat
    fields a same-tick rewrite hides. A capture with no key at all is a
    legacy record and keeps the stat-only comparison, so it still replays.
    """
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError(
            "ERACE", f"the {what}'s directory disappeared mid-inverse",
            real) from None
    try:
        try:
            fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                         dir_fd=dirfd)
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            h = hashlib.sha256()
            offset = 0
            while True:
                chunk = os.pread(fd, 1 << 20, offset)
                if not chunk:
                    break
                offset += len(chunk)
                h.update(chunk)
            return h.hexdigest()
        except OSError:
            return None
        finally:
            os.close(fd)
    finally:
        os.close(dirfd)


def _refuse_substituted_kind(st, capture, real: str, what: str) -> None:
    """The two refusals `_checked_stat` states as constants for the preimage
    sidecar, stated against the capture instead (issue #1038).

    * a different file TYPE than the one that was parked is `EOUTSIDE`, the code
      the preimage side answers for a non-regular sidecar;
    * MORE links than it was parked with is `EMULTILINK`, the code the forward
      `open_confined_write` answers for a multiply-linked target: a name linked
      to the sidecar since it was parked is a live alias whoever holds the other
      name keeps after the rename.

    Split out so both stages of `install_parked_sidecar` state the same two
    refusals rather than inlining two subtly different ones. A witness with no
    capture has nothing to compare against and keeps only the symlink refusal
    `_parked_stat` applies to everything."""
    if not isinstance(capture, dict) or not capture:
        return
    parked_mode = capture.get("mode")
    if isinstance(parked_mode, int) and \
            stat.S_IFMT(st.st_mode) != stat.S_IFMT(parked_mode):
        raise ConfinementError(
            "EOUTSIDE",
            f"the {what} is not the kind of file that was parked, so the "
            "reversal was refused rather than install it over the target",
            real)
    parked_links = capture.get("nlink")
    if isinstance(parked_links, int) and st.st_nlink > parked_links:
        raise FsOpError(
            "EMULTILINK",
            f"the {what} is linked from a name it was not parked with "
            f"({st.st_nlink} links now, {parked_links} when it was parked), so "
            "installing it would hand a live alias to whoever holds the other "
            "name",
            real)


def _refuse_drifted_digest(real: str, capture, what: str, sentence: str) -> None:
    """Compare the parked file's current bytes to the digest
    `park_captured_sidecar` recorded, or do nothing when the capture carries
    none (issue #2650).

    A capture with no `sha256` is a record written before the key existed (a
    durable record replayed by `revl recover`), or a parked directory or a file
    that could not be read at park. Either keeps the stat-only behaviour,
    exactly as `install_captured_sidecar` keeps its stat comparison for a
    witness that carries no capture at all. When the key IS present, a
    mismatch, an unreadable file, or a value that is not a bare lowercase hex
    digest is `EIDENTITY`: the point of the key is to catch the same-tick
    rewrite the stat fields cannot see, so falling back to stat-only would
    admit the very file it exists to refuse.

    Named separately, like `_refuse_drifted_identity`, so the pre-rename and
    post-rename passes of `install_parked_sidecar` state the same comparison
    once rather than inlining two subtly different ones. It is deliberately
    NOT shared with the `restore` path: the preimage sidecar is a file this
    module created and can always read, while the parked file is the caller's
    own and may not be readable at all."""
    if not isinstance(capture, dict) or not capture:
        return
    recorded = capture.get("sha256")
    if recorded is None:
        return
    if not isinstance(recorded, str) or \
            re.fullmatch(r"[0-9a-f]{64}", recorded) is None:
        raise FsOpError(
            "EIDENTITY",
            f"{sentence} (the recorded sha256 is not a lowercase SHA-256 "
            f"digest); the reversal was refused rather than install a file "
            f"that is not {what}",
            real)
    observed = _parked_digest(real, what)
    if observed is None:
        raise FsOpError(
            "EIDENTITY",
            f"{sentence} (the recorded sha256 could not be re-read); the "
            f"reversal was refused rather than install a file that is not "
            f"{what}",
            real)
    if observed != recorded:
        raise FsOpError(
            "EIDENTITY",
            f"{sentence} (sha256 differs); the reversal was refused rather "
            f"than install a file that is not {what}",
            real)


def park_captured_sidecar(src_real: str, dst_real: str) -> dict:
    """Park `src_real` in the garbage slot `dst_real` and return the parked
    inode's captured identity (issue #1038).

    The forward half of the `unrm` check, and the `rm` peer of what
    `snapshot_preimage` records for `restore` (issue #1016). `write` has a held
    descriptor to capture from; `rm` has none, because its sidecar is not a copy
    it made but the removed file itself, moved by a rename. So the capture is
    taken immediately after the rename, from the fresh `O_EXCL`-unique leaf
    inside the garbage directory's own fd, never from a re-walked path string,
    and it records the stamps AS THE PARK LEFT THEM: a rename bumps the inode's
    `ctime`, so capturing before it would record a `ctime_ns` no honest sidecar
    could still have.

    When the parked inode is a regular file that opens `O_RDONLY`, the capture
    also carries `sha256`, the bare lowercase hex digest of its bytes (issue
    #2650). The seven stat fields cannot see a same-length in-place rewrite on
    a filesystem whose inode clock has not ticked; the digest can. Every other
    parked kind, and a file whose mode denies read, stays stat-only, because
    `_parked_digest` cannot read it and `rm` honestly accepts it. The key is
    additive JSON: the witness version does not change, and an install that
    predates the key ignores it."""
    replace_confined(src_real, dst_real)
    st = _parked_stat(dst_real, "garbage sidecar")
    capture = _capture_of(st)
    if stat.S_ISREG(st.st_mode):
        digest = _parked_digest(dst_real, "garbage sidecar")
        if digest is not None:
            capture["sha256"] = digest
    return capture


def install_parked_sidecar(src_real: str, dst_real: str, capture) -> None:
    """Install `rm`'s garbage sidecar back over its target, but only while the
    sidecar is still demonstrably the file that was parked (issue #1038).

    `unrm`'s peer of `install_captured_sidecar`, which does this for `restore`'s
    preimage sidecar (issue #1016). The gap is identical and reached through a
    separate witness and a separate inverse: `resolve_sidecar` proves the SLOT
    is a garbage sidecar this workspace owns, and nothing at all about the FILE
    sitting in it. A parked file lives in `.revl-fs-garbage` for the whole life
    of an activation, so a same-UID writer inside the workspace has that window
    to rewrite it in place, swap it for another inode with the same bytes, link
    a second name to it, or replace it with something that is not a file. The
    inverse then renamed the result over the target and the abort reported a
    clean, residue-free reversal.

    The same three stat refusals as the preimage side, with the same codes:
    `EOUTSIDE` for a symlink or a different file type, `EMULTILINK` for a link
    added since the park, `EIDENTITY` for drifted `(dev, ino)` or `mode`/`size`/
    `mtime_ns`/`ctime_ns`. `(dev, ino)` is what a same-bytes replacement cannot
    forge; `ctime_ns` makes an in-place rewrite visible as soon as the inode
    timestamp clock has ticked, and unlike `mtime_ns` an unprivileged writer
    cannot set it back with `utimes`. It does not catch one that lands inside
    the same tick (issue #2647). `park_captured_sidecar` records a `sha256` for
    a parked regular file it can open for reading, and the digest below is what
    catches that case; a parked directory or a file whose mode denies read
    carries none, because `rm` honestly parks those.

    The stamps are not enough on a filesystem whose inode clock is coarse
    relative to the write (issue #2650): a same-length in-place rewrite can
    leave all seven fields identical. When the capture carries the `sha256`
    `park_captured_sidecar` recorded, the parked bytes are hashed through the
    already-walked directory fd and compared on BOTH passes, before and after
    the rename, with `EIDENTITY` on a mismatch. A recorded digest that is not
    64 lowercase hex characters, and a recorded digest that cannot be re-read,
    are the same refusal: the check never falls back to stat-only. A capture
    with no `sha256` (a legacy record written before the key existed) keeps the
    stat-only behaviour, so an older WAL still replays.

    The one difference from `install_captured_sidecar` is where the type and
    link-count expectations come from. The preimage sidecar is a file this
    module created, so they are constants there. The garbage sidecar is the
    caller's own file, so they are facts `park_captured_sidecar` recorded, and
    they are compared against the record (`_refuse_substituted_kind`). That is
    the difference between refusing a substitution and refusing an honest `rm`
    of a directory or of an already-hardlinked file.

    The check runs again on the INSTALLED result, because the rename is by name:
    re-checking afterwards is what closes the window between the check and the
    syscall, the same way `confirm_landed` re-establishes the forward write
    rather than trusting its pre-syscall check. The second pass drops
    `ctime_ns`, which the rename itself legitimately bumps
    (`INSTALLED_CAPTURE_FIELDS`).

    A refusal RAISES, so the teardown loop records it as `restore-residue`
    against the crossing it was reverting, the outcome item 243 rule 6 already
    defines for an inverse that cannot complete, through the same merged-residue
    Record schema a refused `restore` reaches. No flag, no WAL version, no new
    verdict. The failure direction is deliberate: a sidecar that cannot be shown
    to be the parked one is reported as residue rather than silently installed
    over the target.

    `capture` is the witness's recorded `park_captured_sidecar` capture. A
    witness that carries none (a durable record written before this key existed,
    replayed by `revl recover`) keeps the caller-independent symlink refusal and
    still installs; refusing every such replay would strand a recoverable WAL."""
    before = _parked_stat(src_real, "garbage sidecar")
    _refuse_substituted_kind(before, capture, src_real, "garbage sidecar")
    _refuse_drifted_identity(
        before, capture, SIDECAR_CAPTURE_FIELDS, src_real,
        "the garbage sidecar changed since it was parked", "the parked file")
    _refuse_drifted_digest(
        src_real, capture, "garbage sidecar",
        "the garbage sidecar changed since it was parked")
    replace_confined(src_real, dst_real)
    after = _parked_stat(dst_real, "unremoved target")
    _refuse_substituted_kind(after, capture, dst_real, "unremoved target")
    _refuse_drifted_identity(
        after, capture, INSTALLED_CAPTURE_FIELDS, dst_real,
        "the unremoved target is not the parked file", "the parked file")
    _refuse_drifted_digest(
        dst_real, capture, "unremoved target",
        "the unremoved target is not the parked file")


def remove_confined(real: str) -> None:
    """`os.remove` through the parent's directory fd. A missing target is a
    no-op: an inverse must be idempotent on replay (item 243 rule 5)."""
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        os.unlink(leaf, dir_fd=dirfd)
    except (FileNotFoundError, NotADirectoryError):
        pass
    finally:
        os.close(dirfd)


def mkdir_confined(real: str) -> None:
    """`os.mkdir` through the parent's directory fd."""
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        raise FsOpError("ENOENT", "parent directory does not exist", real) from None
    try:
        os.mkdir(leaf, dir_fd=dirfd)
    except FileExistsError:
        raise FsOpError("EEXIST", "path already exists", real) from None
    finally:
        os.close(dirfd)


def rmdir_confined(real: str) -> None:
    """`os.rmdir` through the parent's directory fd, iff the directory is still
    empty. Total and idempotent: a missing or non-empty directory is left as-is,
    never a raise — `rmdir_if_empty` must never delete a directory the
    activation (or a concurrent writer) populated."""
    parent, leaf = _split(real)
    try:
        dirfd = _open_dirfd(parent)
    except (FileNotFoundError, NotADirectoryError):
        return
    try:
        os.rmdir(leaf, dir_fd=dirfd)
    except OSError:
        pass
    finally:
        os.close(dirfd)


def lexists_confined(real: str) -> bool:
    """Does `real` name something (a dangling symlink included)? A READ, used by
    the bodies for their `ENOENT`/`EEXIST` pre-checks and for an inverse's
    idempotent no-op. It decides nothing about confinement — the mutation that
    follows re-establishes containment through fds regardless of what this said,
    so a lost race here costs an error message, never an escape."""
    if _binding_for_use() is not None:
        return _bound_stat(real) is not None
    return os.path.lexists(real)


#: An asset digest is a sha256 written as 64 lowercase hex characters, the
#: spelling `src/revl/hostref.py` pins into the handle at compile time. Anything
#: else is refused before the open, so "no pin" cannot be spelled as an empty
#: string or as a truncated prefix that would compare equal to nothing.
_SHA256_HEX = re.compile(r"\A[0-9a-f]{64}\Z")


def read_pinned_confined(real: str, expected_sha256: str) -> str:
    """The bytes of `real` as text, and ONLY when they hash to
    `expected_sha256`. A READ helper (item 459 F6).

    This is the one helper in this module that yields file CONTENT rather than a
    fact about a name, so it is written as the narrowest shape that serves a
    runtime asset load and nothing wider:

    * `real` is a path a family 1-3 guard already resolved, and the open is
      re-established through the root-anchored `O_NOFOLLOW` directory walk
      (`_open_dirfd`) rather than by re-traversing the name, so the
      check-to-syscall window the mutations close is closed here too;
    * the OPENED descriptor is `fstat`ed and a non-regular file is refused
      (`ENOTFILE`) before a byte is read, so a directory cannot answer and a
      fifo cannot hang the reader;
    * a digest mismatch returns NOTHING — not the bytes, not their length, not a
      prefix — so the compile-time pin item 459 F1 puts in the handle is
      ENFORCED by the runtime read rather than weakened by it. The comparison is
      `hmac.compare_digest` because the value being compared is a content
      commitment supplied by the caller;
    * a malformed expected digest is refused (`EINVAL`) BEFORE the open, so a
      caller cannot opt out of the pin by passing an empty string.

    It grants strictly less reach than the pattern `stdlib/fs.rvl` already
    documents for a consumer (`resolve_within` plus the consumer's own `open`):
    the same jail decides the path, and the digest must additionally match.
    """
    if not isinstance(expected_sha256, str) or not _SHA256_HEX.match(expected_sha256):
        raise FsOpError(
            "EINVAL",
            "expected digest is not a sha256 written as 64 lowercase hex "
            "characters; a pinned read cannot be asked to skip the pin",
            _sanitized(real))
    parent, leaf = _split(real)
    dirfd = _open_dirfd(parent)
    try:
        fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                     dir_fd=dirfd)
    finally:
        os.close(dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsOpError(
                "ENOTFILE",
                "pinned read target is not a regular file",
                _sanitized(real))
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if not hmac.compare_digest(hashlib.sha256(data).hexdigest(), expected_sha256):
        raise FsOpError(
            "EDIGEST",
            "file content does not match the pinned sha256 recorded when the "
            "asset was resolved at compile time",
            _sanitized(real))
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise FsOpError(
            "EENCODING",
            "file content is not valid UTF-8 text",
            _sanitized(real)) from None


def read_bytes_confined(real: str) -> bytes:
    """The raw bytes of `real`. A READ helper (issue #3456), the content peer of
    `read_pinned_confined` without the digest pin: `stdlib/fs.rvl`'s
    `read_bytes` is built from this.

    The open is the same one `read_pinned_confined` performs — the root-anchored
    `O_NOFOLLOW` directory walk (`_open_dirfd`), the leaf opened `O_NOFOLLOW |
    O_NONBLOCK` from the verified descriptor, `fstat` refusing a non-regular
    file (`ENOTFILE`) before a byte is read — so the check-to-syscall window
    the mutations close is closed here too. What distinguishes the failures is
    the errno the totality wrapper maps: a missing name is `ENOENT`, a name the
    process cannot read is `EACCES`, so a caller can tell "not there" from
    "not readable" from a successful read."""
    parent, leaf = _split(real)
    dirfd = _open_dirfd(parent)
    try:
        fd = os.open(leaf, os.O_RDONLY | _O_NOFOLLOW | _O_NONBLOCK,
                     dir_fd=dirfd)
    finally:
        os.close(dirfd)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise FsOpError(
                "ENOTFILE",
                "read target is not a regular file",
                _sanitized(real))
        chunks: list[bytes] = []
        while True:
            chunk = os.read(fd, 1 << 16)
            if not chunk:
                break
            chunks.append(chunk)
    finally:
        os.close(fd)
    return b"".join(chunks)


def read_text_confined(real: str) -> str:
    """The bytes of `real` decoded as strict UTF-8. A READ helper (issue #3456),
    the text peer of `read_bytes_confined`: `stdlib/fs.rvl`'s `read_text` is
    built from this.

    Same confined open as `read_bytes_confined`, so missing (`ENOENT`) and not
    readable (`EACCES`) answer exactly as they do there. The decode is STRICT:
    one invalid byte raises `EENCODING` rather than replacing the byte or
    answering an empty string, so "not text" is distinguishable from "empty
    file" (`Ok("")`) and from "not there" — the three confusions a
    product-rolled `read_text` could not separate (issue #3456)."""
    data = read_bytes_confined(real)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        raise FsOpError(
            "EENCODING",
            "file content is not valid UTF-8 text",
            _sanitized(real)) from None


def _dir_entry_kind(entry: os.DirEntry) -> str:
    """`file`, `dir`, `link` or `other` for one listed entry, from the entry
    ITSELF: a link is a link whatever it points at, and nothing is followed.
    An entry the host cannot type (it vanished mid-listing on a filesystem
    without `d_type`) is `other`, never an error naming it."""
    try:
        if entry.is_symlink():
            return "link"
        if entry.is_dir(follow_symlinks=False):
            return "dir"
        if entry.is_file(follow_symlinks=False):
            return "file"
    except OSError:
        pass
    return "other"


def _link_inside(real_dir: str, name: str) -> bool:
    """Does the link `name` in `real_dir` resolve inside the jail? Asked of the
    family-1 guard, plus one check: the resolved path must hold no symlink
    component. `os.path.realpath` leaves a link LOOP unresolved rather than
    raising, so without it a loop would answer inside; the ts peer refuses a
    loop, and both tiers answer `False` for it. The target is never opened."""
    try:
        resolved = resolve_within(os.path.join(real_dir, name))
    except FsOpError:
        return False
    root = workspace_root()
    rel = os.path.relpath(resolved, root)
    cur = root
    for part in ([] if rel == os.curdir else rel.split(os.sep)):
        cur = os.path.join(cur, part)
        try:
            if stat.S_ISLNK(os.lstat(cur).st_mode):
                return False
        except OSError:
            return True     # a missing component: a dangling target, by place
    return True


def list_dir_confined(real: str) -> list[dict]:
    """The entries of the directory `real`, one level, sorted by name. A READ
    helper (issue #3979): `stdlib/fs.rvl`'s `list_dir` is built from this.

    The directory is opened through the root-anchored `O_NOFOLLOW` directory
    walk (`_open_dirfd`) and listed from THAT descriptor, so the
    check-to-syscall window the mutations close is closed here too. Each entry
    is `{name, kind, inside}`: `kind` comes from the entry itself (a link is
    reported as `link`, never followed), and `inside` says whether
    `resolve_within` admits it, which for a link is whether its target lands in
    the jail. Hidden names are listed; `.` and `..` are not. The order is the
    code point order of the names, which is the UTF-8 byte order the ts peer
    sorts by. A missing path is `ENOENT`, a path that is not a directory
    `ENOTDIR`; an unreadable directory is `EACCES` through the totality
    wrapper."""
    try:
        fd = _open_dirfd(real)
    except FileNotFoundError:
        raise FsOpError(
            "ENOENT", "the directory to list does not exist",
            _sanitized(real)) from None
    except NotADirectoryError:
        raise FsOpError(
            "ENOTDIR", "the path to list is not a directory",
            _sanitized(real)) from None
    try:
        with os.scandir(fd) as it:
            found = [(e.name, _dir_entry_kind(e)) for e in it]
    finally:
        os.close(fd)
    found.sort(key=lambda pair: pair[0].encode("utf-8", "surrogateescape"))
    return [{"name": name, "kind": kind,
             "inside": kind != "link" or _link_inside(real, name)}
            for name, kind in found]


def is_dir_confined(real: str) -> bool:
    """Is `real` a directory? A READ, the peer of `lexists_confined`, and the
    only observation `stdlib/fs.rvl`'s `is_dir` needs beyond it.

    `real` is a path a family 1-3 guard already resolved, so this follows no
    symlink the membership test has not already seen: `resolve_within` realpaths
    every existing component INCLUDING the leaf, so what arrives here is
    symlink-canonical and inside the root. Like `lexists_confined` it decides
    nothing about confinement, and a lost race costs a stale answer, never an
    escape.

    `os.path.isdir` is deliberate rather than `stat.S_ISDIR` on an `lstat`: it
    is what the ts peer's `fs.statSync(real).isDirectory()` does, and the two
    tiers must answer the same question. Total on its own (it swallows the
    stat error and answers False), and total again through `_make_total`."""
    if _binding_for_use() is not None:
        st = _bound_stat(real)
        return st is not None and stat.S_ISDIR(st.st_mode)
    return os.path.isdir(real)


# ---------------------------------------------------------------------------
# disk-identity queries: same file / containment, decided by (dev, ino)
# ---------------------------------------------------------------------------
# `same_file`/`relation` on `stdlib/fs.rvl` answer "do these two spellings
# name the same thing on disk?" A lexical comparison of resolved strings misses
# the cases an operator grant actually meets: a symlink, `/var` against
# `/private/var`, `..` through a link, a case-only difference on a
# case-insensitive volume, a bind mount, a hard link. So the answer is walked
# from file identity instead: strict-realpath each spelling (every existing
# component resolved, so links and `..`-through-a-link are canonicalized), then
# stat each prefix of the result from the filesystem root down and compare the
# `(st_dev, st_ino)` chains. A case-only difference on a case-insensitive
# volume stats to the same inode; a bind mount and a hard link share the leaf's
# inode; a symlink spelling collapses in realpath. What cannot be decided is
# refused with a named `FsOpError` — a dangling link, a missing path, an
# unreadable component — and never answered `Disjoint`.
#
# These two are READ helpers in the enumeration (so a body may call them and they
# are total), but they are NOT confined to the workspace root: the grant check
# compares a candidate directory against paths outside any session jail (the
# application's state directory, the home directory, the filesystem root). They
# observe identity only, never content, and their refusals name the caller's own
# spelling, never a resolved target.


def _identity_chain(spelled: str) -> list[tuple[int, int]]:
    """The `(st_dev, st_ino)` of every component of `spelled`'s strict realpath,
    from the filesystem root down to the leaf. Raises `FsOpError` (ENOENT for a
    missing path or a dangling link, ELOOP for a link loop, EACCES for an
    unreadable component, EINVAL for a NUL) naming the caller's spelling."""
    refuse_unusable_path(spelled)
    try:
        real = os.path.realpath(spelled, strict=True)
    except OSError as exc:
        code = _errno_code(exc)
        if code == "ENOENT":
            try:
                dangling = os.path.islink(spelled)
            except (OSError, ValueError):
                dangling = False
            if dangling:
                # the message carries the code only, as the ts peer's does: it
                # names no path, and the refusal's `path` is the caller's own
                # spelling, never the resolved one
                raise FsOpError(
                    "ENOENT",
                    "dangling symlink: its target does not exist (ENOENT)",
                    _sanitized(spelled)) from None
        raise FsOpError(
            code, f"path cannot be resolved ({code})",
            _sanitized(spelled)) from None
    # the realpath'd spelling has no symlink components left, so stat'ing each
    # prefix follows nothing new; a component that vanished or was swapped
    # mid-walk is the lost race this observation honestly cannot close, and it
    # raises rather than answering.
    chain: list[str] = []
    cur = real
    while True:
        chain.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    chain.reverse()
    ids: list[tuple[int, int]] = []
    for prefix in chain:
        try:
            st = os.stat(prefix)
        except OSError as exc:
            code = _errno_code(exc)
            raise FsOpError(
                code,
                f"a component of the resolved path cannot be stat'ed ({code})",
                _sanitized(spelled)) from None
        ids.append((st.st_dev, st.st_ino))
    return ids


def same_file_identity(a: str, b: str) -> bool:
    """Do `a` and `b` name the same file on disk, whatever the spelling? A READ:
    the leaf `(st_dev, st_ino)` of each strict-realpath'd chain, compared. True
    for a symlinked spelling, `/var` against `/private/var`, a case-only
    difference on a case-insensitive volume, a bind mount and a hard link —
    every case a lexical string comparison misses. Total through `_make_total`;
    a missing or dangling path is a named `FsOpError`, never a `False`."""
    return _identity_chain(a)[-1] == _identity_chain(b)[-1]


def path_relation(a: str, b: str) -> str:
    """How `a` and `b` relate on disk: "same", "contains" (`a` is an ancestor
    directory of `b`), "within" (`b` is an ancestor directory of `a`) or
    "disjoint". Decided by identity along each path's resolved ancestry, so it
    holds for every spelling that names the same files. "disjoint" is answered
    only when both chains were fully walked and share no prefix beyond the
    common ancestors; any failure raises instead. Total through `_make_total`."""
    chain_a = _identity_chain(a)
    chain_b = _identity_chain(b)
    if chain_a[-1] == chain_b[-1]:
        return "same"
    common = 0
    for id_a, id_b in zip(chain_a, chain_b):
        if id_a != id_b:
            break
        common += 1
    if common == len(chain_a):
        return "contains"
    if common == len(chain_b):
        return "within"
    return "disjoint"


# ---------------------------------------------------------------------------
# apply totality over the enumeration (item 422 F6)
# ---------------------------------------------------------------------------
# Last statement in the module, so every entry point above is already defined
# and every INTERNAL call (`open_confined_write` -> `resolve_within`,
# `discard_write` -> `remove_confined`, ...) goes through the wrapped global too.
# Driven by the tables rather than by a decorator per function, so the
# single-choke-point enumeration and the totality guarantee cannot drift apart:
# `tests/test_fs_confinement_families.py` asserts every listed name is wrapped.
for _family in PATH_FAMILIES.values():
    for _entry in _family:
        globals()[_entry] = _make_total(_entry, globals()[_entry])
for _entry in READ_HELPERS:
    globals()[_entry] = _make_total(_entry, globals()[_entry])
finalize_committed_sidecar = _make_total(
    "finalize_committed_sidecar", finalize_committed_sidecar)
del _family, _entry

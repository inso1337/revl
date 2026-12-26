"""The whole-compile cache `revl test` keeps between calls (issue #3508 item 3)
and a placement boot shares between its conductor and the processes it spawns
(issue #4394).

Three runs of one group of tests in a row pay the compile every time; for a
small group the compile is most of a py run, so a project that calls
`revl test` once per group pays it at every call. This module keys the
compiled result — the IR, and separately the emitted module of a tier — by a
hash of every source the compilation reads, the compiler's own digest and
the flags that change the output, so a call whose key is present skips
parse, check, lower and emit. A changed file changes the key, so nothing
stale is served.

Two entry kinds live in one per-user directory (`REVL_CACHE_DIR`, default
`$XDG_CACHE_HOME/revl` or `~/.cache/revl`, under a `compile/` subdirectory;
`REVL_COMPILE_CACHE=off` disables the cache entirely):

* a `compile-` entry holds the IR a `revl test` call compiled, under a key of
  the compiler digest, the working directory, `REVL_IMPORT_PATH`, the
  admission flags, and the hash of every file named on the command line. The
  entry also records every file the compile read (modules and non-module
  host files) with its text hash, and a listing digest of each directory
  those reads came from; a later call with the same key re-hashes those files
  and listings and serves the IR only when every one is unchanged, so a file
  a `use` pulled in — or a new file that could now win a resolution — is a
  miss, not a stale hit;
* an `emit-` entry holds what one tier's emitter produced, under a key of the
  compiler digest, a digest of that backend's own sources, the tier, the
  emit keyword arguments and a hash of the exact IR emitted.

The format is data only: a JSON document. Reading never imports, evaluates
or unpickles anything; any entry that does not decode exactly (unreadable,
truncated, another key, another format) is a miss and the unit is rebuilt.
Writes are atomic (temp file, then rename), reads never follow a symlink and
are refused past `MAX_ENTRY_BYTES`. Nothing here runs when the install
carries no `.py` sources, because the compiler digest could not then tell
one compiler from another.
"""
from __future__ import annotations

import contextlib
import functools
import hashlib
import json
import os
import tempfile

from ._paths import backends_root, relpath_or_abs
from .unit_cache import compiler_digest, has_sources

#: Bumped whenever the entry layout below changes.
FORMAT = 1

#: The largest entry this compiler reads back; a larger one is a miss.
MAX_ENTRY_BYTES = 64 * 1024 * 1024

# Opening an entry never follows a symlink where the platform can say so.
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

#: Spellings of `REVL_COMPILE_CACHE` that turn the cache off.
_OFF = frozenset({"0", "off", "no", "false"})

#: Directories a backend digest does not descend into.
_SKIP_DIRS = frozenset({"__pycache__", "node_modules", "target", ".venv",
                        "venv", "build", "dist", ".git"})

#: The largest backend file hashed into a backend digest; a larger one
#: contributes its name and size only.
_MAX_BACKEND_FILE = 32 * 1024 * 1024


def enabled() -> bool:
    """Whether the cache is on: not disabled by `REVL_COMPILE_CACHE=off` and
    the install carries its sources (so the compiler digest is meaningful)."""
    if os.environ.get("REVL_COMPILE_CACHE", "").strip().lower() in _OFF:
        return False
    return has_sources()


def cache_dir() -> str | None:
    """The directory entries live in, or None when the cache is off. The
    location is per user, never inside the project: `REVL_CACHE_DIR` names the
    revl cache root, the default is `$XDG_CACHE_HOME/revl` or `~/.cache/revl`."""
    if not enabled():
        return None
    root = os.environ.get("REVL_CACHE_DIR")
    if not root:
        base = os.environ.get("XDG_CACHE_HOME") or os.path.join(
            os.path.expanduser("~"), ".cache")
        root = os.path.join(base, "revl")
    return os.path.join(root, "compile")


def _entry_path(directory: str, prefix: str, key: dict) -> str:
    blob = json.dumps(key, sort_keys=True).encode("utf-8")
    return os.path.join(directory, prefix + hashlib.sha256(blob).hexdigest()
                        + ".json")


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _hash_file(path: str) -> str | None:
    """The hash of a file's text read the way the compile's loader reads it
    (UTF-8, universal newlines), or None when it cannot be read."""
    try:
        with open(path, encoding="utf-8") as handle:
            return _hash_text(handle.read())
    except (OSError, UnicodeError, ValueError):
        return None


def _dir_listing_digest(dirname: str) -> str | None:
    """A digest of a directory's entry names, so a file ADDED to a directory
    a resolution searches (and could now win) is a miss. None when the
    directory cannot be listed."""
    try:
        names = sorted(os.listdir(dirname))
    except OSError:
        return None
    return _hash_text("\0".join(names))


def _read_entry_nofollow(entry_path: str, key: dict) -> dict | None:
    """The entry stored under exactly `key`, or None. EVERY failure to read,
    parse or match the entry is a miss (the unit is rebuilt): a damaged entry
    can be nested deeply enough to exhaust the stack or large enough to
    exhaust memory, and neither may escape the caller. The open never follows
    a symlink planted at the entry's name."""
    try:
        fd = os.open(entry_path, os.O_RDONLY | _NOFOLLOW)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            if os.fstat(handle.fileno()).st_size > MAX_ENTRY_BYTES:
                return None
            blob = handle.read(MAX_ENTRY_BYTES + 1)
        if len(blob) > MAX_ENTRY_BYTES:
            return None
        entry = json.loads(blob)
        if not isinstance(entry, dict) or entry.get("key") != key:
            return None
        return entry
    except (OSError, RecursionError, MemoryError, TypeError, ValueError,
            AttributeError, KeyError, IndexError, json.JSONDecodeError):
        return None


def _write_entry(entry_path: str, entry: dict) -> None:
    """Write atomically (temp file, then rename), so a reader sees a whole
    entry or none. The rename replaces a directory entry and never writes
    through a symlink planted at the entry's name. A failure to write leaves
    the caller's result unchanged and no temporary file behind."""
    tmp = None
    try:
        blob = json.dumps(entry, separators=(",", ":"))
        directory = os.path.dirname(entry_path)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=directory, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(blob)
        os.replace(tmp, entry_path)
        tmp = None
    except (OSError, RecursionError, MemoryError, TypeError, ValueError):
        return
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp)


# --- the whole-compile (IR) entries ----------------------------------------


def compile_key(files: list[str], flags: dict) -> dict | None:
    """The key of the compile `revl test` runs over `files`: the compiler
    digest (its own version and code), the working directory (provenance is
    recorded relative to it), `REVL_IMPORT_PATH` (the compile-time search
    path), the admission/output flags, and the hash of every named file.
    None when the cache is off or a named file cannot be read — the compile
    itself reports that refusal."""
    directory = cache_dir()
    if directory is None:
        return None
    inputs = []
    for name in files:
        path = os.path.abspath(name)
        digest = _hash_file(path)
        if digest is None:
            return None
        inputs.append([path, digest])
    # the given order, not sorted: a root's position is provenance-relevant
    # (a declaration without its own file falls back to `paths[0]`)
    return {
        "kind": "compile",
        "format": FORMAT,
        "compiler": compiler_digest(),
        "cwd": os.getcwd(),
        "import_path": os.environ.get("REVL_IMPORT_PATH", ""),
        "flags": dict(flags),
        "inputs": inputs,
    }


def lookup_compile(key: dict) -> dict | None:
    """The IR stored under `key`, served only when every file the compile
    read and every directory listing it resolved against are unchanged, or
    None."""
    directory = cache_dir()
    if directory is None:
        return None
    entry = _read_entry_nofollow(_entry_path(directory, "compile-", key), key)
    if entry is None:
        return None
    reads = entry.get("reads")
    dirs = entry.get("dirs")
    ir = entry.get("ir")
    if not isinstance(reads, dict) or not isinstance(dirs, dict):
        return None
    if not isinstance(ir, dict):
        return None
    for path, digest in reads.items():
        if not isinstance(path, str) or not isinstance(digest, str):
            return None
        if _hash_file(path) != digest:
            return None
    for dirname, digest in dirs.items():
        if not isinstance(dirname, str) or not isinstance(digest, str):
            return None
        if _dir_listing_digest(dirname) != digest:
            return None
    return ir


def note_compile(key: dict | None, ir: dict, report: dict) -> None:
    """Store the IR a compile produced under `key`, together with every file
    the compile read (hashed) and the listing digest of each directory those
    reads came from, so a later `lookup_compile` serves it only while every
    one is unchanged. A None key (the cache off, or a named file unreadable)
    stores nothing, and so does a read set that cannot be hashed end to end:
    an entry that cannot be validated whole is never written. A refusal
    never reaches here — the compile raises before any store."""
    if key is None:
        return
    directory = cache_dir()
    reads = {path: _hash_text(text)
             for path, text in report.get("disk_reads", {}).items()}
    complete = True
    for path in report.get("host_file_reads", []):
        digest = _hash_file(path)
        if digest is None:
            complete = False
            break
        reads[path] = digest
    dirs = {}
    if complete:
        for dirname in sorted({os.path.dirname(path) for path in reads}):
            digest = _dir_listing_digest(dirname)
            if digest is None:
                complete = False
                break
            dirs[dirname] = digest
    if complete and directory is not None:
        _write_entry(_entry_path(directory, "compile-", key),
                     {"key": key, "reads": reads, "dirs": dirs, "ir": ir})


def compile_for_test(files: list[str], profile, flags: dict) -> dict:
    """`compile_files(files, profile=profile)` with the whole-compile cache:
    a call whose key is present and whose recorded reads are unchanged gets
    the stored IR and skips parse, check, lower and emit; any other call
    compiles and stores the result. A refusal compiles again every time (and
    is stored never), so the error a cold call gives is the error every call
    gives."""
    from .compiler import compile_files  # noqa: PLC0415 - lazy, no cycle

    key = compile_key(files, flags)
    if key is not None:
        ir = lookup_compile(key)
        if ir is not None:
            return ir
    report: dict = {}
    ir = compile_files(list(files), profile=profile, report=report)
    note_compile(key, ir, report)
    return ir


#: The flags key of the placement boot compile (issue #4394): the conductor
#: and every process it spawns compile the same roots with the same defaults,
#: so the one entry the conductor stores at plan time is the entry each child
#: serves its running manifest from. Distinct from `revl test`'s flags so the
#: two doors never mistake one another's entries.
PLACEMENT_BOOT_FLAGS: dict = {"door": "placement-boot"}


def compile_cached(files: list[str], flags: dict) -> dict:
    """`compile_files(files)` under the whole-compile cache: a call whose key
    is present and whose recorded reads are unchanged gets the stored IR and
    skips parse, check and lower; any other call compiles and stores the
    result, so the next caller over the same sources is served.

    This is the door a spawned placement process boots through (issue #4394,
    PERF-45): the conductor stores the entry at plan time with `note_compile`,
    and each child serves its running manifest from it instead of recompiling
    the whole composition, so an N-process placement pays one compile instead
    of N. A miss — the cache off, changed sources, a sandboxed boot whose
    mounts read differently — compiles cold and stores, exactly as before.
    The IR a hit serves is the one a cold compile gives: the entry is data
    only and every read it records is re-hashed before it is served."""
    from .compiler import compile_files  # noqa: PLC0415 - lazy, no cycle

    key = compile_key(files, flags)
    if key is not None:
        ir = lookup_compile(key)
        if ir is not None:
            return ir
    report: dict = {}
    ir = compile_files(list(files), report=report)
    note_compile(key, ir, report)
    return ir


# --- the per-tier emitted-module entries ------------------------------------


@functools.lru_cache(maxsize=None)
def _backend_digest(backend: str) -> str:
    """sha256 over the files of the backend's own tree (`backends/<tier>`),
    so a changed emitter invalidates every entry it produced. Bounded: the
    walk skips tool caches, and a file past `_MAX_BACKEND_FILE` contributes
    its name and size only."""
    digest = hashlib.sha256()
    root = os.path.join(str(backends_root()), backend)
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            path = os.path.join(dirpath, name)
            rel = relpath_or_abs(path, root)
            try:
                size = os.path.getsize(path)
                digest.update(rel.encode("utf-8") + b"\0"
                              + str(size).encode() + b"\0")
                if size <= _MAX_BACKEND_FILE:
                    with open(path, "rb") as handle:
                        digest.update(handle.read())
            except OSError:
                digest.update(rel.encode("utf-8") + b"\0unreadable\0")
            digest.update(b"\0")
    return digest.hexdigest()


def emitted_key(backend: str, ir: dict, kwargs: dict) -> dict | None:
    """The key of one tier's emission: the compiler digest, a digest of the
    backend's own sources, the tier, the emit keyword arguments and a hash of
    the exact IR emitted. None when the cache is off or the IR is not JSON
    text (it always is for a compiled document, but the emitter is not the
    place to assume it)."""
    directory = cache_dir()
    if directory is None:
        return None
    try:
        ir_blob = json.dumps(ir, sort_keys=True)
        kwargs_blob = json.dumps(kwargs, sort_keys=True, default=str)
    except (TypeError, ValueError, RecursionError):
        return None
    return {
        "kind": "emit",
        "format": FORMAT,
        "compiler": compiler_digest(),
        "backend": backend,
        "backend_sources": _backend_digest(backend),
        "kwargs": kwargs_blob,
        "ir_sha256": hashlib.sha256(ir_blob.encode("utf-8")).hexdigest(),
    }


def lookup_emitted(key: dict):
    """The emitted module stored under `key`, or None. The key already
    carries the IR hash and the backend's source digest, so a key match is a
    hit; the value must be a string or a JSON object (what an emitter
    returns), anything else is a miss."""
    directory = cache_dir()
    if directory is None:
        return None
    entry = _read_entry_nofollow(_entry_path(directory, "emit-", key), key)
    if entry is None:
        return None
    source = entry.get("source")
    if not isinstance(source, (str, dict)):
        return None
    return source


def note_emitted(key: dict | None, value) -> None:
    """Store an emission under `key` when it is JSON text (a string or an
    object of strings, what the tiers' emitters return); anything else is
    emitted fresh every call."""
    if key is None:
        return
    directory = cache_dir()
    if directory is None:
        return
    try:
        json.dumps(value, separators=(",", ":"))
    except (TypeError, ValueError, RecursionError):
        return
    _write_entry(_entry_path(directory, "emit-", key),
                 {"key": key, "source": value})

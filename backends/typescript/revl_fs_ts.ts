// Node-tier host support for the witnessed `stdlib/fs.rvl` catalog on the ts
// tier (roadmap item 369, the ts peer of backends/python/revl_fs_workspace.py).
//
// ---------------------------------------------------- how stdlib/fs.rvl reaches it
// item 410 stage 5: `stdlib/fs.rvl`'s `@ts` externs import this module's
// per-extern entry points directly via `= @ts ref fsWrite from ".../revl_fs_ts.ts"`
// (the multi-root stdlib-ref import: origin selects the install root, the runner
// provides `__REVL_STDLIB_REF_ROOT__`, the ref is hash-pinned in the IR). The
// thunk resolves and loads this module at the extern's FIRST CALL, so no host
// code runs at artifact load. Each op's logic lives in its exported entry point
// (`fsWrite`/`fsRm`/`fsMove`/`fsMkdir` + the inverses `fsRestore`/`fsUnrm`/
// `fsUnmove`/`fsRmdirIfEmpty`), returning the `{ kind, value }` Result / Unit the
// witnessed frame reads.
//
// Three more entry points carry the OBSERVATION half of the surface
// (`fsResolveWithin`/`fsLexists`/`fsIsDir`, near the bottom of this file). They
// are what lets a CONSUMER's own `@ts` body reach the jail without importing
// this module at all: `stdlib/fs.rvl` re-exposes them as `pure` revl externs, so
// a consumer asks revl for a confined path and then reads it with plain
// `node:fs`. Observation only — the write primitives an earlier seam exported
// are item 422 F1 itself and stay gone.
//
// Historically these helpers were reached through `globalThis.__revlFs`: a
// verbatim `@ts` body cannot carry its own `import`, and these helpers need
// `node:fs` (real filesystem), which the deliberately environment-neutral
// runtime.ts must not drag in (it imports zero node builtins, so it stays
// browser-targetable). The `globalThis.__revlFs` install below is RETAINED for
// one deprecation release for out-of-tree embedders (and the harness's
// `fs_host_install`) that still pre-import this module for the global; nothing
// in-tree depends on it after the ref migration. It now carries the GUARD
// surface only: the unconfined primitives it used to publish (`replace`,
// `remove`, `writeFile`, `mkdirOne`, `rmdir`, `snapshot`) were themselves the
// escape described below, so they are gone rather than deprecated.
//
// ============================================================================
// The four path families (roadmap item 422 F1-F4, ported from the py tier)
// ============================================================================
//
// An earlier revision of this module claimed the py analog's contract was
// "preserved verbatim": symlinks resolved before the membership check, the
// guard applied to the inverse path too, the sidecars inside the root. It was
// not. `resolveWithin` guarded the paths that routed through it and nothing
// else, and three families of paths reached a filesystem syscall around it.
// The py tier closed the same four in `037d14aa`; this is that fix ported, not
// redesigned, and the claim is maintained here as the same EXPLICIT enumeration
// (`PATH_FAMILIES` below) with one guard entry point per family.
//
// 1. `named-endpoint` (`resolveWithin`), a path an op was HANDED: `write`'s
//    target, `rm`'s target, `move`'s two endpoints, `mkdir`'s target, and every
//    inverse's TARGET. Realpathed (must #1: symlinks resolved BEFORE the
//    membership test) and refused unless it lands inside the root.
// 2. `sidecar-directory` (`garbageDir`, `preimageDir`, `freshSidecar`), the
//    reversal machinery's OWN directories and the files made inside them (must
//    #3). Previously `path.join` + `fs.mkdirSync(d, { recursive: true })`,
//    returned unresolved. `mkdirSync` with `recursive` SUCCEEDS on a
//    pre-existing symlink, so one planted `.revl-fs-garbage` /
//    `.revl-fs-preimage` link inside the workspace redirected every preimage
//    snapshot and every parked `rm` OUT of the root, exfiltrating workspace
//    bytes and giving the attacker the file an inverse would later rename back
//    in. The directory is now created non-recursively, `lstat`-checked to be a
//    real directory rather than a link, and returned only after `resolveWithin`
//    confirms it; `freshSidecar` re-resolves its directory, requires it to BE
//    one of the two, and guards the leaf.
// 3. `inverse-source` (`resolveSidecar`), an inverse's SOURCE endpoint:
//    `fsRestore`'s `preimage`, `fsUnrm`'s `garbage`. Previously handed straight
//    to `replace()`, which is a RENAME, so the source is REMOVED from where it
//    lives: a witness naming a file outside the root both STOLE it and
//    DESTROYED it at its original location (and the inverse was reconstructible
//    by `revl recover` from a forged WAL witness, with no revl source
//    involved). The source now goes through `resolveSidecar`, which confines it
//    AND requires it to be a sidecar this workspace itself produced.
// 4. `syscall-time` (`openConfinedWrite`, `writeThrough`, `snapshotPreimage`,
//    `confirmLanded`, `replaceConfined`, `removeConfined`, `mkdirConfined`,
//    `rmdirConfined`, `closeHandle`, `discardWrite`, and the READ-side
//    `readPinnedConfined`), the mutation itself, plus the one read that holds
//    an fd from `openSync`. The family is "the syscall, with the descriptor in
//    hand", not "the write": `readPinnedConfined` reads CONTENT through a
//    `O_NOFOLLOW` fd rather than by name, which is the same property the write
//    half needs and the same reason it cannot live in a read helper.
//    The write half's motivating incident: `resolveWithin` followed by a
//    separate NAME-BASED `fs.writeFileSync` leaves a check-to-syscall window,
//    and a competing writer in the workspace that swapped the leaf for a
//    symlink won it (measured: diverted a witnessed write outside the root
//    within 88 attempts). The read half had the identical window — family 1
//    resolves the leaf ONCE, and the pre-fix read re-resolved it BY NAME — so
//    `readPinnedConfined` moved here for the same reason. See "what node cannot
//    express" for exactly how far this is closed here and where it is only
//    narrowed.
//
// # HARDLINKS, which realpath cannot see at all
//
// An inside name and an outside name can be two directory entries for the SAME
// inode. Every path-based check passes while the write mutates the file outside
// the root, and the undo's rename then replaces the NAME and breaks the link,
// so the inside file reads as reverted while the outside file keeps the
// attacker's bytes, residue no discharge descriptor enumerates. Writing
// through an fd does not help (the fd names the same shared inode), so the
// honest control is REFUSAL: `openConfinedWrite` `fstat`s the fd it opened and
// returns `EMULTILINK` when `nlink > 1`. A refused write is an `Err`, which
// registers no inverse, so there is no undo to mislead. The cost is stated
// plainly: a legitimately hardlinked file inside the workspace cannot be
// witnessed-written.
//
// # A write never lies (the py tier's item 431(b), ported)
//
// `openConfinedWrite` holds an fd, so a competing writer that unlinks the leaf
// between the open and the write does not divert the bytes, they reach the
// inode the check admitted, which by then is an ORPHAN with no directory entry.
// Reporting `Ok` would then claim a mutation at a path that does not hold it.
// So `confirmLanded` compares `(st_dev, st_ino)` on the leaf against the fd
// that was written, and a parted name is `Err(ERACE)`, which registers no
// inverse. `discardWrite` removes the preimage sidecar and removes the created
// leaf ONLY while it still holds our inode, removing by name after a lost race
// would delete the competing writer's file, which is not ours to remove.
//
// # What node CANNOT express, stated rather than silently weakened
//
// The py guard closes the check-to-syscall window by walking down from the root
// one component at a time with `O_NOFOLLOW` and performing every syscall
// through a directory fd (`os.open(..., dir_fd=)`, `os.replace(...,
// src_dir_fd=)`, `os.unlink(..., dir_fd=)`). Node's `fs` exposes no `*at()`
// family at all: there is no `openat`, `renameat`, `unlinkat`, `mkdirat` or
// `fstatat`, and `fs.opendirSync` hands back no usable directory fd. Without a
// native addon the dirfd walk is not expressible here. What IS expressible, and
// what this module therefore does:
//
//   * `assertRealDirChain` lstats every component from the root down to the
//     parent immediately before each syscall and refuses a symlinked or
//     non-directory component by TYPE (a dangling link, which realpath
//     normalizes happily, is caught too);
//   * the write's leaf is opened `O_NOFOLLOW`, so the leaf itself cannot be
//     swapped for a symlink in the window that remains;
//   * the open is re-verified against the name (`assertLeafIsFd`): the chain is
//     re-walked and the leaf's `(dev, ino)` must equal the opened fd's. A swap
//     of an intermediate component during the open therefore has to be undone
//     so precisely that the same inode is still reachable at the inside name,
//     which means a hardlink, and `nlink > 1` is refused;
//   * every byte goes through the verified fd, never by name, and the preimage
//     is read back out of that same fd;
//   * `confirmLanded` re-establishes the same `(dev, ino)` identity afterwards.
//
// The residual, named: the rename-based ops (`rm`, `move`, and the inverses)
// have only `fs.renameSync`, which is by name. POSIX `rename` does not follow a
// symlink at either LEAF (it moves the link itself), so the leaf is not the
// exposure; an intermediate DIRECTORY component swapped between
// `assertRealDirChain` and the `renameSync` is, and node cannot close that.
// The py tier can and does. Two things bound it: the inverses can only ever
// consume a sidecar this workspace produced (family 3), and both endpoints are
// re-checked. A ts tier that needs the py tier's guarantee needs an `*at()`
// binding, which is a native-addon decision this module does not get to make.
//
// `list_dir`: the chain is walked and the directory opened `O_DIRECTORY |
// O_NOFOLLOW`, which holds it by identity. On Linux the names are then read
// through that descriptor (`/proc/self/fd/N` reaches the open directory, not a
// path resolved again), so the listing is the admitted directory's. Node has no
// such door elsewhere (macOS's `/dev/fd/N` cannot be read as a directory), so
// there the names are read by path, and the listing is kept only if, after the
// read, the walk still reaches the same `(dev, ino)` and the ctime of every
// directory from the root down to the listed one's parent is unchanged (a
// rename changes it and it cannot be set back). A raced listing is taken again
// up to `OPEN_ATTEMPTS` times, then answers `ERACE`. The residual, named: on a
// host without `/proc`, a swap made and undone within one timestamp tick of the
// filesystem is not detected; and a sibling created or removed in a parent
// directory on every attempt answers `ERACE` where py lists.
//
// The APFS CoW clone is the other casualty: `fs.copyFileSync` with
// `COPYFILE_FICLONE` clones BY NAME, and reopening the target by name is
// exactly the race the fd exists to avoid, so `snapshotPreimage` copies through
// the fd instead. Snapshots of a large file are no longer O(1) on APFS; a
// correct snapshot is worth more than a cheap one.
//
// # Scoped roots: narrowing the process root to a session/fiber (issue #3919)
//
// `REVL_FS_WORKSPACE` names the PROCESS root. A host running several sessions
// under one process root can additionally NARROW the root per scope with
// `narrowWorkspaceRoot` (issue #3919): the narrowed root rides in an
// AsyncLocalStorage, so whatever the scope starts inherits it while a sibling
// session in the same process keeps its own; it is validated against the root
// already in force, so it is never wider than the process root, and a request
// that would widen is refused BY NAME with `ESCOPE`. While a scope is active,
// `workspaceRoot()` returns the narrowed root, so the whole jail confines to
// it, and a write into another session's active scoped root is refused with a
// message naming both roots. Peer of the py tier's `narrow_workspace_root`.
//
// # Why the inverses are `acquire`, not `pure`
//
// Same shape as the py tier: the inverses MUTATE (they unlink or rename real
// files), so they are `acquire`, not `pure` — a `pure` spelling would misreport
// the effect (invisible to the G8 audit) and leave them callable from any pure
// position. item 243 rule 3 requires a witnessed extern's declared inverse to
// be non-emitting and non-witnessed, and the parser refuses a `[caps]` bracket
// on `pure` and `acquire` alike, so there is no capability-scoped spelling of an
// inverse; of the two admissible classifications only `acquire` reports the
// mutation, and it is effect-position-bound (a bare inverse call from a plain
// `fn` is refused, G4). `acquire` mandates an `undo`; the reversal is terminal,
// so each names the `fsSettled` no-op. The residual authority is shrunk too: an
// inverse's entire reach is to move a sidecar THIS WORKSPACE PRODUCED back over
// a path inside the same workspace, or delete a path inside the workspace.

import * as fs from 'node:fs'
import * as path from 'node:path'
import { createHash, randomUUID, timingSafeEqual } from 'node:crypto'
import { AsyncLocalStorage } from 'node:async_hooks'

/** The environment variable naming the session workspace root (ts tier, same
 * name and semantics as the py tier, backends/python/revl_fs_workspace.py). */
export const WORKSPACE_ENV = 'REVL_FS_WORKSPACE'

/** Version of the scoped-root host API (issue #3919), the peer of py
 * `SCOPED_ROOT_API_VERSION`. */
export const SCOPED_ROOT_API_VERSION = 1

/** The current scope's stack of narrowed roots (innermost last). An
 * AsyncLocalStorage — node's fiber/task-local store — so anything the scope
 * starts (a promise chain, a `Worker`-adjacent async resource created inside
 * it) inherits the narrowed root, while a sibling session in the same
 * process keeps its own. Peer of py `_scoped_roots_var` (a ContextVar). */
const scopedRootsAls = new AsyncLocalStorage<readonly string[]>()

/** Process-wide registry of ACTIVE scoped roots: realpath'd label ->
 * refcount. Deliberately NOT async-local: session A's refusal must be able to
 * name session B's root when both run under one process root. Peer of py
 * `_scoped_registry`. */
const scopedRegistry = new Map<string, number>()

function registerScopedRoot(label: string): void {
  scopedRegistry.set(label, (scopedRegistry.get(label) ?? 0) + 1)
}

function unregisterScopedRoot(label: string): void {
  const remaining = (scopedRegistry.get(label) ?? 0) - 1
  if (remaining > 0) scopedRegistry.set(label, remaining)
  else scopedRegistry.delete(label)
}

/** An ACTIVE scoped root (other than the one in force) that contains `real`,
 * if any — the sibling session root a refused path landed in. Peer of py
 * `_sibling_scoped_root`. */
function siblingScopedRoot(real: string): string | undefined {
  const scope = scopedRootsAls.getStore()
  const current = scope !== undefined && scope.length > 0
    ? scope[scope.length - 1]
    : undefined
  for (const label of scopedRegistry.keys()) {
    if (label !== current && isWithin(label, real)) return label
  }
  return undefined
}

/** Subdirectory names, inside the root, that hold the reversal machinery. Both
 * are inside the workspace root (must #3), so a target under them still passes
 * `resolveWithin`. */
export const GARBAGE_DIRNAME = '.revl-fs-garbage'
export const PREIMAGE_DIRNAME = '.revl-fs-preimage'

/** The sidecar `kind` tokens `freshSidecar`/`resolveSidecar` speak, mapped to
 * their directory name. `rm` parks in `garbage`; `write` snapshots in
 * `preimage`. Peer of py `SIDECAR_KINDS`. */
export const SIDECAR_KINDS: Record<string, string> = {
  garbage: GARBAGE_DIRNAME,
  preimage: PREIMAGE_DIRNAME,
}

/** Every family of paths in this slice that can reach a filesystem syscall, and
 * the guard entry points that family must route through. This table IS the
 * single-choke-point claim, stated so it can be tested:
 * `tests/fs_confinement_families.test.ts` asserts the family set and scans the
 * per-extern entry points of this very module to prove every mutating call is
 * one of the `syscall-time` entry points and every path handed to one was bound
 * from a family 1-3 guard. Adding a family means editing this table and that
 * test. Peer of py `PATH_FAMILIES`. */
export const PATH_FAMILIES: Record<string, readonly string[]> = {
  'named-endpoint': ['resolveWithin'],
  'sidecar-directory': ['garbageDir', 'preimageDir', 'freshSidecar'],
  'inverse-source': ['resolveSidecar'],
  'syscall-time': ['openConfinedWrite', 'writeThrough', 'snapshotPreimage',
    'confirmLanded', 'replaceConfined', 'installCapturedSidecar',
    'parkCapturedSidecar', 'installParkedSidecar',
    'removeConfined', 'mkdirConfined', 'rmdirConfined', 'closeHandle',
    'discardWrite', 'readPinnedConfined', 'readBytesConfined',
    'readTextConfined', 'listDirConfined'],
}

/** Read-only helpers an entry point may call. They observe and mutate nothing,
 * so they belong to no family; listing them here is what lets the family scan
 * refuse EVERYTHING else instead of maintaining a hand-kept exception list.
 *
 * They are also what the OBSERVATION entry points (`fsResolveWithin`,
 * `fsLexists`, `fsIsDir`) are built from. Observation is the half of this module
 * a consumer's own `@ts` body legitimately needs, and before those entry points
 * existed the only way to reach it from a user-origin body was to guess a
 * relative specifier into the install tree. Widening this list is still a
 * deliberate edit: a read helper is a new way to LOOK at the filesystem through
 * the jail. Peer of py `READ_HELPERS`.
 *
 * `sameFileIdentity` and `pathRelation` are the one deliberate exception to
 * "through the jail": they answer a question ABOUT the boundary rather than
 * inside it — whether two spellings name the same file on disk — so they take
 * ARBITRARY paths and never consult the workspace root. That is what
 * `stdlib/fs.rvl`'s `same_file`/`relation` need: an operator grant is checked
 * against the application's own state directory, the user's home and the
 * filesystem root, all outside any session workspace. They observe identity
 * only (`dev:ino` along each resolved ancestry), never content, and every
 * failure is a named `FsOpError` — never a guessed answer. */
export const READ_HELPERS: readonly string[] = ['lexistsConfined', 'isDirConfined',
  'readPinnedConfined', 'readBytesConfined', 'readTextConfined',
  'listDirConfined', 'sameFileIdentity', 'pathRelation']

/** Which positional arguments of a `syscall-time` entry point are PATHS (and so
 * must have come from a family 1-3 guard). The rest are handles or data. Peer
 * of py `SYSCALL_PATH_ARGS`. */
export const SYSCALL_PATH_ARGS: Record<string, readonly number[]> = {
  openConfinedWrite: [0],
  writeThrough: [],
  snapshotPreimage: [],
  confirmLanded: [],
  replaceConfined: [0, 1],
  installCapturedSidecar: [0, 1],
  parkCapturedSidecar: [0, 1],
  installParkedSidecar: [0, 1],
  removeConfined: [0],
  mkdirConfined: [0],
  rmdirConfined: [0],
  closeHandle: [],
  discardWrite: [],
  readPinnedConfined: [0],
  readBytesConfined: [0],
  readTextConfined: [0],
  listDirConfined: [0],
}

const O_NOFOLLOW = fs.constants.O_NOFOLLOW ?? 0
const O_NONBLOCK = fs.constants.O_NONBLOCK ?? 0

/** The FsError record shape a forward op returns on the `Err` branch. Mirrors
 * `stdlib/fs.rvl`'s `FsError = { code, message, path }`. */
export interface FsError {
  code: string
  message: string
  path: string
}

/** A witnessed fs op (or its inverse) could not run. Carries the same
 * (code, message, path) shape the `FsError` record uses, so an entry point can
 * turn it straight into an `Err(...)` on the forward path, the peer of the py
 * `FsOpError`. */
export class FsOpError extends Error {
  code: string
  detail: string
  path: string
  constructor(code: string, message: string, p = '') {
    super(`${code}: ${message} (${p})`)
    this.name = 'FsOpError'
    this.code = code
    this.detail = message
    this.path = p
  }
  asError(): FsError {
    return { code: this.code, message: this.detail, path: this.path }
  }
}

/** The boundary refusal specifically: a path (a target, a sidecar, or an
 * inverse's source) did not resolve inside the session workspace root, or no
 * root was configured. A subclass of `FsOpError` so an entry point needs one
 * `catch`, and a distinct type so a caller (and the test suite) can tell a
 * confinement refusal from an ordinary `ENOENT`. */
export class ConfinementError extends FsOpError {
  constructor(code: string, message: string, p = '') {
    super(code, message, p)
    this.name = 'ConfinementError'
  }
}

// ---------------------------------------------------------------------------
// totality: every guard entry point throws FsOpError or nothing (py 422 F6)
// ---------------------------------------------------------------------------

/** A path safe to put in a refusal's `path` field. A NUL cannot survive into a
 * log line or a WAL witness verbatim, so it is escaped; anything that is not a
 * string at all is stringified rather than crashing the refusal. */
function sanitized(p: unknown): string {
  if (typeof p !== 'string') return String(p)
  return p.replace(/\0/g, '\\x00')
}

/** Refuse a path no filesystem name can hold, BEFORE any syscall sees it. The
 * only member today is the embedded NUL, which node rejects with a `TypeError`
 * (`ERR_INVALID_ARG_VALUE`) rather than an errno error, so it escaped the
 * entry points' `catch` and broke fs.rvl's `-> Result[_, FsError]` contract.
 * The message names what the author can do (item 274). */
function refuseUnusablePath(p: unknown): void {
  if (typeof p === 'string' && p.indexOf('\0') !== -1) {
    throw new FsOpError(
      'EINVAL',
      'path contains a NUL byte, which no filesystem name can hold; pass the '
      + 'same path with the NUL removed. A witnessed fs path is a plain name, '
      + 'relative to the session workspace root or absolute inside it, never '
      + 'raw bytes or a length-prefixed buffer',
      sanitized(p),
    )
  }
}

/** `ENOENT`, `ELOOP`, ... for an errno node attached to a thrown `Error`. Falls
 * back to `EIO` for anything carrying no recognisable code, so the
 * `FsError.code` tag is always a short machine token. */
function errnoCode(e: unknown): string {
  const code = (e as { code?: unknown })?.code
  return typeof code === 'string' && /^E[A-Z0-9]+$/.test(code) ? code : 'EIO'
}

/** Wrap one guard entry point so it throws `FsOpError` or nothing.
 *
 * Applied over `PATH_FAMILIES` + `READ_HELPERS` at module init, so the
 * enumeration that states the choke point is also what states the totality: a
 * fifth entry point is total the moment it is listed, and cannot be added to
 * the table without gaining the property. An `FsOpError` (`ConfinementError`
 * included) passes through untouched, the guard's own refusals already carry a
 * code, a sentence and a path, and re-wrapping them would flatten the
 * confinement refusal a caller and the test suite distinguish by type. */
function makeTotal<F extends (...a: never[]) => unknown>(name: string, fn: F): F {
  const total = ((...args: never[]) => {
    try {
      return fn(...args)
    } catch (e) {
      if (e instanceof FsOpError) throw e
      const first = args.length > 0 ? args[0] : ''
      const message = (e as { message?: string })?.message ?? String(e)
      const where = (e as { path?: unknown })?.path ?? first
      throw new FsOpError(errnoCode(e), `${name} failed (${message})`,
        sanitized(where))
    }
  }) as F
  ;(total as { isTotalGuard?: boolean }).isTotalGuard = true
  return total
}

/** The kernel's own symlink budget for one resolution. A walk that follows more
 * links than this is refused, never answered with the raw `ELOOP` (whose
 * `path` would name an outside link, #3284). */
const SYMLINK_BUDGET = 40

/** The name components of `p` after its filesystem root (a relative `p` has
 * none), in order and NOT normalized. Link text on Windows may use either
 * separator. */
function pathComponents(p: string): string[] {
  const rest = p.slice(path.parse(p).root.length)
  return rest.split(path.sep === '\\' ? /[\\/]/ : '/')
}

/** `os.path.realpath` for a path whose LEAF may not exist yet (a write/mkdir
 * target). node's `fs.realpathSync` throws ENOENT on a missing path, so when it
 * fails this walks the path the way py's `os.path.realpath` does: one component
 * at a time from the filesystem root, `lstat` on each, a symlink replaced by its
 * text pushed back onto the walk (so every component of the TEXT is resolved in
 * turn too), a missing component kept as written. Symlinks in every existing
 * component are therefore resolved BEFORE the membership test (must #1).
 *
 * Two answers this walk must give exactly as py does (#3235, #3284):
 * - a DANGLING link is not a missing leaf. Its target is what the containment
 *   check must see, so a link inside the root pointing outside is refused,
 *   never answered as an in-root miss (the Ok(true)/EOUTSIDE oracle).
 * - a `..` inside link text applies to the RESOLVED component before it. A
 *   lexical join (`<ws>/inlink/../X` collapsed to `<ws>/X`) would answer
 *   EOUTSIDE or Ok depending on whether `<outside>/X` exists.
 *
 * Every lstat/readlink failure is an ordinary missing component, as in py's
 * non-strict realpath, so the walk itself throws only when the symlink budget
 * runs out: `ConfinementError('EOUTSIDE')` naming `spelled`, the caller's own
 * path, never the outside link the walk had reached. */
function realpathish(p: string, spelled: string = p): string {
  const abs = path.resolve(p)
  try {
    return fs.realpathSync.native(abs)
  } catch {
    // a missing leaf, a dangling link or a loop: walk it as py does
  }
  // a stack of components still to walk; the next one is at the end
  const rest = pathComponents(abs).reverse()
  let cur = path.parse(abs).root
  let links = 0
  while (rest.length > 0) {
    const name = rest.pop() as string
    if (name === '' || name === '.') continue
    if (name === '..') {
      cur = path.dirname(cur)
      continue
    }
    const next = path.join(cur, name)
    let link: string | null = null
    try {
      if (fs.lstatSync(next).isSymbolicLink()) link = fs.readlinkSync(next)
    } catch {
      // not there, not a directory, or it vanished between the two calls
    }
    if (link === null) {
      cur = next
      continue
    }
    if (++links > SYMLINK_BUDGET) {
      throw new ConfinementError(
        'EOUTSIDE',
        'path follows more symlinks than one resolution allows, so it cannot be '
        + 'shown to stay inside the session workspace root',
        sanitized(spelled),
      )
    }
    // a RELATIVE target resolves against the link's REAL parent, `cur`, so a
    // symlinked directory cannot launder a relative target into an in-root miss
    if (path.isAbsolute(link)) cur = path.parse(link).root
    // the text is split, never normalized: a `..` in it must meet the resolved
    // component before it, not be collapsed lexically against the spelled one
    for (const part of pathComponents(link).reverse()) rest.push(part)
  }
  return cur
}

/** The PROCESS-level workspace root, realpath-resolved. Throws
 * `ConfinementError('EWORKSPACE', ...)` when unset or not a directory, an fs
 * op with no configured root is refused, never silently allowed to touch the
 * whole filesystem (peer of py `process_workspace_root`). This is the
 * ceiling every scoped root is measured against (issue #3919). */
export function processWorkspaceRoot(): string {
  const root = process.env[WORKSPACE_ENV]
  if (!root) {
    throw new ConfinementError(
      'EWORKSPACE',
      `no session workspace root configured (set ${WORKSPACE_ENV})`,
      '',
    )
  }
  const real = fs.realpathSync.native(root)
  if (!fs.statSync(real).isDirectory()) {
    throw new ConfinementError(
      'EWORKSPACE',
      'configured session workspace root is not a directory',
      real,
    )
  }
  return real
}

/** The workspace root in force for the CURRENT scope: the innermost root
 * narrowed by `narrowWorkspaceRoot` when a session/fiber scope is active
 * (issue #3919), else the process root (`processWorkspaceRoot`).
 *
 * Every guard entry point reads the root through here, so a narrowed scope
 * confines the whole jail — named endpoints, sidecar directories, inverse
 * sources and the syscall-time checks alike — to the scoped root, and a scope
 * can never be wider than the process root because narrowing is validated
 * against the root already in force. Peer of py `workspace_root`. */
export function workspaceRoot(): string {
  const scope = scopedRootsAls.getStore()
  if (scope !== undefined && scope.length > 0) return scope[scope.length - 1]
  return processWorkspaceRoot()
}

/** The narrowed root in force for the current scope, or undefined when the
 * process root applies (issue #3919). Peer of py `scoped_workspace_root`. */
export function scopedWorkspaceRoot(): string | undefined {
  const scope = scopedRootsAls.getStore()
  return scope !== undefined && scope.length > 0 ? scope[scope.length - 1] : undefined
}

/** Narrow the workspace root to `p` for the current scope (a session or
 * fiber), inherited by whatever the scope starts, for the duration of `fn`
 * (issue #3919). Peer of py `narrow_workspace_root`.
 *
 * `p` is realpath-resolved and must be a directory inside the root ALREADY in
 * force (`workspaceRoot()`), so a scope is never wider than its enclosing
 * scope and the outermost scope is never wider than the process root. A
 * request that would widen is refused BY NAME with `ESCOPE`, naming both the
 * attempted root and the root in force. While the scope is active, a path
 * inside ANOTHER session's active scoped root is refused with a message
 * naming both roots. */
export function narrowWorkspaceRoot<T>(p: string, fn: () => T): T {
  refuseUnusablePath(p)
  const current = workspaceRoot()
  const target = path.isAbsolute(p) ? p : path.join(current, p)
  let real: string
  try {
    real = fs.realpathSync.native(path.normalize(target))
  } catch {
    throw new ConfinementError(
      'ESCOPE', 'scoped workspace root is not a directory', sanitized(p))
  }
  if (!fs.statSync(real).isDirectory()) {
    throw new ConfinementError(
      'ESCOPE', 'scoped workspace root is not a directory', sanitized(p))
  }
  if (!isWithin(current, real)) {
    throw new ConfinementError(
      'ESCOPE',
      `scoped workspace root '${real}' would widen the root in force ` +
      `'${current}'; a scope root is never wider than the process root`,
      sanitized(p),
    )
  }
  registerScopedRoot(real)
  const parent = scopedRootsAls.getStore() ?? []
  let result: T
  try {
    result = scopedRootsAls.run([...parent, real], fn)
  } catch (e) {
    unregisterScopedRoot(real)
    throw e
  }
  if (result instanceof Promise) {
    // an async scope stays registered until its promise settles: the ALS
    // store itself propagates through the awaits, so the registry entry must
    // live exactly as long, or a sibling session's root would vanish from the
    // process while its session is still running
    return (result as unknown as Promise<unknown>)
      .finally(() => unregisterScopedRoot(real)) as unknown as T
  }
  unregisterScopedRoot(real)
  return result
}

/** The family-1 refusal text. When the refused path lands inside another
 * session's ACTIVE scoped root, the message names BOTH roots, so a
 * cross-session write is legible in the refusal itself (issue #3919). Peer of
 * py `_escape_message`. */
function escapeMessage(root: string, real: string): string {
  const sibling = siblingScopedRoot(real)
  if (sibling !== undefined) {
    return `path escapes the session workspace root '${root}': it lies ` +
      `inside another session's scoped root '${sibling}'`
  }
  return 'path escapes the session workspace root'
}

/** True iff `real` is the root itself or a descendant of it. The `+ path.sep`
 * guards against a sibling that merely shares the root as a name prefix
 * (`/ws` vs `/ws-evil`), the peer of py `_is_within`. */
function isWithin(root: string, real: string): boolean {
  return real === root || real.startsWith(root + path.sep)
}

// ---------------------------------------------------------------------------
// family 1: named endpoints
// ---------------------------------------------------------------------------

/** Realpath `p` (must #1: symlinks resolved BEFORE the check) and refuse it
 * unless it lands inside the session workspace root. A relative path is taken
 * relative to the root.
 *
 * This is the `named-endpoint` family's guard: every path an op is HANDED
 * routes through it, forward ops and inverses alike (must #2). It is not the
 * whole story, see `PATH_FAMILIES` for the other three families. A resolved
 * path is a CHECKED path, not yet a safe syscall: the `syscall-time` helpers
 * are what reach the filesystem, and they re-establish what they can rather
 * than trusting this string a second time. */
function rawResolveWithin(p: string): string {
  // refused BEFORE realpath, whose `lstat` would throw a `TypeError` no caller
  // catches. Family 1 is where every caller-supplied path enters, so one check
  // here covers the four forward ops and every inverse endpoint
  // (`resolveSidecar` routes through here too).
  refuseUnusablePath(p)
  const root = workspaceRoot()
  const target = path.isAbsolute(p) ? p : path.join(root, p)
  const real = realpathish(target, p)
  if (!isWithin(root, real)) {
    throw new ConfinementError(
      'EOUTSIDE',
      escapeMessage(root, real),
      // the CALLER's spelling, never `real`: the resolved path is the on-disk
      // case and the target of every symlink, which would answer "does this
      // exist" for any path outside the root (#3184)
      sanitized(p),
    )
  }
  return real
}

// ---------------------------------------------------------------------------
// how a checked path becomes as safe a syscall as node allows
// ---------------------------------------------------------------------------

/** Refuse a syscall-time path that `resolveWithin` did not produce. It returns
 * an absolute, symlink-resolved, normalised path, so one that `path.normalize`
 * would change, or that carries a `..` component, was never admitted by it.
 * `isWithin` is a string prefix test and `path.relative` collapses `..`, so
 * `<root>/../outside/x` would otherwise pass both and walk out of the root.
 * Peer of py `_refuse_unnormalised`. */
function refuseUnnormalised(p: string): void {
  // `path.normalize` keeps a trailing separator where py `normpath` strips it,
  // and a trailing one makes the kernel follow a symlink leaf; refuse it too
  // (a bare filesystem root is the one path that legitimately ends in one).
  if (typeof p !== 'string' || p.split(path.sep).includes('..')
      || path.normalize(p) !== p
      || (p.endsWith(path.sep) && p !== path.parse(p).root)) {
    throw new ConfinementError(
      'EOUTSIDE',
      'syscall-time paths must be normalised paths inside the session '
      + 'workspace root',
      sanitized(p))
  }
}

/** Refuse `realDir` unless every component from the workspace root down to it
 * is a REAL directory, checked by `lstat` so a symlink is refused by TYPE and a
 * dangling link (which realpath normalizes happily) is caught too.
 *
 * This is node's stand-in for the py guard's `O_NOFOLLOW` directory-fd walk.
 * The py version resolves each component exactly once and performs the syscall
 * relative to the fd it ends up holding, so no component can be re-pointed
 * underneath it. Node exposes no `*at()` syscall, so this re-walks by name and
 * the syscall re-walks by name again: a component swapped between the two is a
 * window the py tier does not have. See "what node CANNOT express" at the top.
 * Every caller pairs it with the strongest fd-side check its syscall allows
 * (`O_NOFOLLOW` at the leaf, an `(dev, ino)` identity check against the fd). */
function assertRealDirChain(realDir: string): void {
  const root = workspaceRoot()
  refuseUnnormalised(realDir)
  if (!isWithin(root, realDir)) {
    throw new ConfinementError(
      'EOUTSIDE', 'path escapes the session workspace root', realDir)
  }
  const rel = path.relative(root, realDir)
  const parts = rel === '' ? [] : rel.split(path.sep)
  let cur = root
  for (const part of parts) {
    cur = path.join(cur, part)
    const st = fs.lstatSync(cur)   // ENOENT/ELOOP propagate; callers translate
    if (st.isSymbolicLink()) {
      throw new ConfinementError(
        'EOUTSIDE',
        'a directory component of the path is a symlink, so the syscall would '
        + 'leave the session workspace root',
        cur,
      )
    }
    if (!st.isDirectory()) {
      throw new FsOpError('ENOTDIR', 'a path component is not a directory', cur)
    }
  }
}

/** A resolved path as (parent directory, leaf name), refusing the root itself,
 * no op may replace or remove the workspace root. Peer of py `_split`. */
function splitLeaf(real: string): [string, string] {
  const root = workspaceRoot()
  refuseUnnormalised(real)
  if (real === root) {
    throw new ConfinementError(
      'EWORKSPACE', 'the workspace root itself is not a valid target', real)
  }
  return [path.dirname(real), path.basename(real)]
}

/** `(dev, ino)` of an open fd, as a comparable string. `bigint: true` is what
 * makes this exact: the default `Stats` carries `ino` as a double, which loses
 * precision on a large inode number and would make two different files compare
 * equal. */
function fdIdentity(fd: number): string {
  const st = fs.fstatSync(fd, { bigint: true })
  return `${st.dev}:${st.ino}`
}

/** `(dev, ino)` of a NAME, without following a symlink at the leaf, or `null`
 * when the name does not resolve. */
function nameIdentity(real: string): string | null {
  try {
    const st = fs.lstatSync(real, { bigint: true })
    return `${st.dev}:${st.ino}`
  } catch {
    return null
  }
}

/** Does `real` still name the very inode `fd` holds?
 *
 * The chain is re-walked first, so neither a swapped directory component nor a
 * symlink planted at the leaf can make a different inode answer yes, and the
 * comparison is on `(dev, ino)` rather than on the path string. `false` for a
 * vanished leaf, a replaced one, or a walk that no longer reaches the parent:
 * every "the name and the fd have parted" case, which is exactly what all three
 * callers need to know. Peer of py `_leaf_is_handle`. */
function leafIsFd(fd: number, real: string): boolean {
  try {
    const [parent] = splitLeaf(real)
    assertRealDirChain(parent)
  } catch {
    return false
  }
  const named = nameIdentity(real)
  return named !== null && named === fdIdentity(fd)
}

// ---------------------------------------------------------------------------
// family 2: the sidecar directories and the files made inside them
// ---------------------------------------------------------------------------

/** The resolved path of a sidecar directory, refusing a symlink.
 *
 * `fs.mkdirSync(d, { recursive: true })`, what this used to do, SUCCEEDS on a
 * pre-existing symlink, because its existence check follows links, and the old
 * callers then returned the unresolved `d`. One symlink named `.revl-fs-garbage`
 * or `.revl-fs-preimage` inside the workspace therefore redirected the whole
 * reversal machinery outside the root. Here the directory is created
 * NON-recursively (so an existing name is an `EEXIST` we then inspect) and
 * `lstat`ed: a symlink is refused by TYPE, not merely resolved and compared, so
 * a dangling link is caught too. `resolveWithin` then confirms containment. */
function sidecarDirReal(kind: string, create: boolean): string {
  const name = SIDECAR_KINDS[kind]
  if (name === undefined) {
    throw new ConfinementError('EWORKSPACE', `unknown sidecar kind \`${kind}\``, '')
  }
  const root = workspaceRoot()
  const p = path.join(root, name)
  if (create) {
    try {
      fs.mkdirSync(p, 0o700)
    } catch (e) {
      if (errnoCode(e) !== 'EEXIST') throw e
    }
  }
  let st: fs.Stats
  try {
    st = fs.lstatSync(p)
  } catch (e) {
    if (errnoCode(e) === 'ENOENT') {
      // not created yet and we were told not to create it: nothing can
      // legitimately live inside it, so name the (absent) directory.
      return p
    }
    throw e
  }
  if (st.isSymbolicLink()) {
    throw new ConfinementError(
      'EOUTSIDE',
      `the \`${name}\` sidecar directory is a symlink; the reversal machinery `
      + 'must live inside the session workspace root',
      p,
    )
  }
  if (!st.isDirectory()) {
    throw new ConfinementError(
      'EWORKSPACE', `the \`${name}\` sidecar path is not a directory`, p)
  }
  return resolveWithin(p)
}

/** The session garbage directory, created inside the workspace root (must #3)
 * and returned RESOLVED. `rm` renames its target in here; `unrm` renames it
 * back out. */
function rawGarbageDir(): string {
  return sidecarDirReal('garbage', true)
}

/** The preimage-snapshot directory, created inside the workspace root (must #3)
 * and returned RESOLVED. `write` snapshots the target's preimage in here;
 * `restore` reads it. */
function rawPreimageDir(): string {
  return sidecarDirReal('preimage', true)
}

/** The sidecar `kind` whose directory is `realDir`, or a refusal. Keeps
 * `freshSidecar` from being handed an arbitrary directory: the only places a
 * sidecar may be made are the two the reversal machinery owns. */
function sidecarKindOf(realDir: string): string {
  for (const kind of Object.keys(SIDECAR_KINDS)) {
    if (realDir === sidecarDirReal(kind, false)) return kind
  }
  throw new ConfinementError(
    'EOUTSIDE',
    'a sidecar may only be created in the session garbage or preimage directory',
    realDir,
  )
}

/** A unique, non-colliding path inside `directory` for a snapshot or a parked
 * file, the uuid keeps concurrent ops and repeated same-name removals from
 * clobbering one another's sidecars.
 *
 * `directory` is re-resolved and required to BE one of the two sidecar
 * directories, and the returned leaf is itself put through `resolveWithin`, so
 * the sidecar path is a guarded path and not merely a string joined onto a
 * guarded one. Peer of py `fresh_sidecar`. */
function rawFreshSidecar(directory: string, tag: string): string {
  const realDir = resolveWithin(directory)
  sidecarKindOf(realDir)
  return resolveWithin(
    path.join(realDir, `${tag}-${randomUUID().replace(/-/g, '')}`))
}

// ---------------------------------------------------------------------------
// family 3: an inverse's source endpoint
// ---------------------------------------------------------------------------

/** The guard for an inverse's SOURCE endpoint: `fsRestore`'s `preimage`,
 * `fsUnrm`'s `garbage`.
 *
 * Confinement to the root is necessary but not sufficient. The inverses are
 * `pure` (item 243 rule 3 leaves no capability-scoped spelling for them), so
 * this is a capability-free primitive callable from any pure position, and
 * `rename` REMOVES what it names as a source. Admitting any confined path would
 * still make the inverses an arbitrary move-anything-inside-the-workspace
 * primitive, and admitting an unconfined one made them a steal-and-destroy
 * primitive for the whole filesystem (item 422 F1).
 *
 * So the source is restricted to the matching sidecar directory: an inverse may
 * consume only a sidecar this workspace itself produced. Returns the resolved
 * path, which may not exist, the caller checks, because a replayed inverse
 * whose sidecar is already consumed must no-op (item 243 rule 5). */
function rawResolveSidecar(p: string, kind: string): string {
  const real = resolveWithin(p)
  const realDir = sidecarDirReal(kind, false)
  if (path.dirname(real) !== realDir || real === realDir) {
    throw new ConfinementError(
      'EOUTSIDE',
      `an inverse may only consume a sidecar from the session ${kind} directory`,
      real,
    )
  }
  return real
}

// ---------------------------------------------------------------------------
// family 4: the mutations themselves
// ---------------------------------------------------------------------------

/** An open, verified write fd plus what the caller needs to finish the op.
 * Holding the fd across the snapshot and the write is the point: containment,
 * file type and link count were established ON THIS FD. Peer of py
 * `WriteHandle`. */
export class WriteHandle {
  fd: number
  real: string
  created: boolean
  mode: number
  atimeMs: number
  mtimeMs: number
  /** the preimage sidecar `snapshotPreimage` took, so `discardWrite` can remove
   * it when the write is abandoned after the snapshot. The entry point cannot
   * clean it up itself: the family scan requires every path reaching a mutation
   * to be bound from a family 1-3 guard, and a snapshot's return value is not
   * one. */
  preimage = ''
  /** identity of the preimage SIDECAR as `snapshotPreimage` captured it (issue
   * #1016), carried on the witness so `fsRestore` can prove the file it is
   * about to install is still the one that was captured. Null until a snapshot
   * is taken. Peer of py `WriteHandle.capture`. */
  capture: SidecarCapture | null = null
  constructor(fd: number, real: string, created: boolean, st: fs.BigIntStats) {
    this.fd = fd
    this.real = real
    this.created = created
    this.mode = Number(st.mode) & 0o7777
    this.atimeMs = Number(st.atimeMs)
    this.mtimeMs = Number(st.mtimeMs)
  }
}

/** How many times the open/create pair is retried before giving up. Only a
 * writer racing the very same leaf can consume an attempt, and each attempt is
 * one syscall, so a small bound keeps an honest concurrent creation from
 * failing while refusing to spin against a hostile one. */
const OPEN_ATTEMPTS = 8

/** Open the leaf of `real`, creating it if it does not exist, and report which
 * happened.
 *
 * `O_NOFOLLOW` is the point: `resolveWithin` saw a real file (or nothing), so a
 * symlink here means the leaf was swapped after the check, refused as a
 * confinement failure, never followed. The open/create pair races a concurrent
 * writer of the same name in both directions (the file can appear between the
 * open and the create, or vanish between the create and the retry), so it
 * retries a bounded number of times rather than surfacing the raw errno.
 *
 * The fd is `O_RDWR`, not `O_WRONLY`, because the preimage snapshot is read
 * back out of this very fd rather than reopening the target by name, reading
 * the name a second time is exactly the race the fd exists to avoid. A target
 * the process may write but not read is therefore refused (`EACCES`), which is
 * the honest outcome: without read access there is no preimage, and without a
 * preimage the write is not reversible. */
function openLeaf(real: string): [number, boolean] {
  for (let attempt = 0; attempt < OPEN_ATTEMPTS; attempt++) {
    try {
      return [fs.openSync(real, fs.constants.O_RDWR | O_NOFOLLOW | O_NONBLOCK),
        false]
    } catch (e) {
      const code = errnoCode(e)
      if (code === 'EISDIR') {
        throw new FsOpError(
          'ENOTFILE', 'write target exists and is not a regular file', real)
      }
      if (code !== 'ENOENT') {
        // ELOOP: the leaf is a symlink now, though `resolveWithin` saw a real
        // file. That is exactly the swapped-leaf race, refused.
        throw new ConfinementError(
          'EOUTSIDE',
          `the write target changed under the confinement check (${code})`,
          real,
        )
      }
    }
    try {
      return [fs.openSync(
        real, fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_EXCL,
        0o666), true]
    } catch (e) {
      if (errnoCode(e) !== 'EEXIST') throw e
    }
  }
  throw new FsOpError(
    'ERACE',
    'the write target kept appearing and vanishing under a concurrent writer, '
    + 'so no open could be verified',
    real,
  )
}

/** Open `p` for writing, inside the root, with the narrowest check-to-syscall
 * window node allows and without a hardlink write-through.
 *
 * Order matters: resolve (family 1), assert every directory component from the
 * root down is a real directory, open the leaf `O_NOFOLLOW`, re-assert the
 * chain and require the leaf's `(dev, ino)` to be the fd's, and only THEN
 * `fstat` to decide whether the file is writable at all. Nothing is truncated
 * by the open, so a refusal leaves the target byte-identical.
 *
 * Refusals, all as `FsOpError` (an `Err` on the forward path, which registers
 * no inverse):
 *   * `EOUTSIDE`   - outside the root, a symlinked directory component, or a
 *     symlink where the check saw a real file (a lost race, refused rather
 *     than followed);
 *   * `ENOENT`     - the parent directory does not exist (we create no
 *     directories, so the inverse leaves zero residue);
 *   * `ENOTFILE`   - the target exists and is not a regular file;
 *   * `EMULTILINK` - the target has more than one link. `realpath` cannot see
 *     through a hardlink and writing through the fd would still mutate the
 *     shared inode, so a multiply-linked target is refused outright;
 *   * `ERACE`      - a concurrent writer kept the leaf appearing and vanishing,
 *     or parted the name from the inode the open admitted. */
function rawOpenConfinedWrite(p: string): WriteHandle {
  const real = resolveWithin(p)
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    const code = errnoCode(e)
    if (code === 'ENOENT' || code === 'ENOTDIR') {
      throw new FsOpError('ENOENT', 'parent directory does not exist', real)
    }
    throw new ConfinementError(
      'EOUTSIDE',
      `the path to the write target changed under the confinement check (${code})`,
      real,
    )
  }
  const [fd, created] = openLeaf(real)
  try {
    if (!leafIsFd(fd, real)) {
      throw new FsOpError(
        'ERACE',
        'the write target was replaced by a concurrent writer while it was '
        + 'being opened, so the fd and the name have parted',
        real,
      )
    }
    const st = fs.fstatSync(fd, { bigint: true })
    if (!st.isFile()) {
      throw new FsOpError(
        'ENOTFILE', 'write target exists and is not a regular file', real)
    }
    if (st.nlink > 1n) {
      throw new FsOpError(
        'EMULTILINK',
        'write target has more than one hard link, so the write would reach an '
        + 'inode the workspace boundary cannot confine',
        real,
      )
    }
    return new WriteHandle(fd, real, created, st)
  } catch (e) {
    fs.closeSync(fd)
    throw e
  }
}

/** Release a `WriteHandle`'s fd. Idempotent. */
function rawCloseHandle(handle: WriteHandle): void {
  if (handle.fd >= 0) {
    fs.closeSync(handle.fd)
    handle.fd = -1
  }
}

/** Refuse the write unless `handle.real` still names the inode that was written
 * (the py tier's item 431(b), ported).
 *
 * Confinement is not in question here: the bytes went through a verified fd and
 * reached the inode the check admitted, inside the root, whatever the name did
 * afterwards. The question is whether the WITNESS is true. A competing writer
 * that unlinks the leaf mid-call leaves that inode an orphan, and reporting
 * `Ok` then claims a mutation at a path that does not hold it, the discharge
 * descriptor would enumerate a write nobody can see, and the registered undo
 * would restore a preimage over a forward change that never became visible. So
 * a parted name is `ERACE`, and `Err` registers no inverse. */
function rawConfirmLanded(handle: WriteHandle): void {
  if (!leafIsFd(handle.fd, handle.real)) {
    throw new FsOpError(
      'ERACE',
      'the write target was removed or replaced by a concurrent writer while '
      + 'the write was in flight, so this path does not hold the bytes '
      + 'written; nothing outside the session workspace root was reached and no '
      + 'undo was registered. Retry the write, or serialize with the other '
      + 'writer before retrying',
      handle.real,
    )
  }
}

/** Abandon a write that failed after the open: remove the preimage sidecar it
 * snapshotted, and, if the open CREATED the target and the name still holds
 * that very inode, remove the target again.
 *
 * A forward op that returns `Err` registers no inverse (Ok-conditional
 * registration, item 243), so anything the failed attempt left behind would be
 * residue nothing enumerates. An existing target is left alone, the open does
 * not truncate, so it still holds its original bytes.
 *
 * The inode check on the created branch is not decoration. Removing BY NAME
 * after a lost race would delete whatever the competing writer put at that
 * name, which is neither ours to remove nor residue of ours: the file we
 * created is by then an unlinked orphan that vanishes when the fd closes. */
function rawDiscardWrite(handle: WriteHandle): void {
  if (handle.preimage) {
    removeConfined(handle.preimage)
    handle.preimage = ''
  }
  if (handle.created && leafIsFd(handle.fd, handle.real)) {
    removeConfined(handle.real)
  }
}

/** Truncate and write `contents` THROUGH the verified fd, never by name, so
 * the bytes reach the inode `openConfinedWrite` admitted and no other. */
function rawWriteThrough(handle: WriteHandle, contents: string): void {
  fs.ftruncateSync(handle.fd, 0)
  const data = Buffer.from(contents, 'utf-8')
  let offset = 0
  while (offset < data.length) {
    offset += fs.writeSync(handle.fd, data, offset, data.length - offset, offset)
  }
}

/** Snapshot the open target into a fresh preimage sidecar, and return the
 * sidecar's path (the witness's `preimage`).
 *
 * The source is the verified fd, not a name, so the snapshot cannot be raced
 * into copying some other file; the destination is a guarded sidecar path
 * (family 2) opened `O_CREAT|O_EXCL|O_NOFOLLOW` inside a chain-checked
 * directory. The py tier takes an APFS `fclonefileat` CoW clone from the fd;
 * node's only clone is `copyFileSync(COPYFILE_FICLONE)`, which is BY NAME, so
 * the portable fd-to-fd copy is the only honest option here and the O(1)
 * snapshot is lost. Mode and mtime are restored so a restored preimage is not
 * silently re-permissioned.
 *
 * A snapshot that cannot be taken is an `ESNAPSHOT` refusal, never a raw throw:
 * a write with no preimage is not reversible, so the honest outcome is to
 * refuse before a byte is written. The sidecar is recorded on the handle so
 * `discardWrite` can remove it when a LATER step refuses. */
/** The sidecar facts captured at snapshot time and re-checked by the inverse
 * (issue #1016). `dev`/`ino` name the inode (what a same-bytes replacement
 * cannot forge), `nlink` is the hardlink control the forward path spells
 * `EMULTILINK`, `mode`/`size` the shape, and `mtimeNs`/`ctimeNs` the stamps.
 * `ctimeNs` makes an IN-PLACE rewrite visible as soon as the inode timestamp
 * clock has ticked, and unlike `mtimeNs` an unprivileged writer cannot set it
 * back with `utimes`. It does NOT catch one that lands inside the same tick:
 * on a filesystem whose inode clock is coarse relative to the tamper window all
 * seven fields stay equal (issues #2652, #2666). That is why a capture can also
 * record the sha256 of the sidecar's bytes, which does not depend on clock
 * resolution.
 *
 * Peer of py `SIDECAR_CAPTURE_FIELDS`, recorded as decimal STRINGS: node's only
 * nanosecond-resolution stat is the `bigint` one, and a bigint is not
 * WAL-serializable. The comparison is equality either way. */
export interface SidecarCapture {
  dev: string
  ino: string
  mode: string
  nlink: string
  size: string
  mtimeNs: string
  ctimeNs: string
  /** The sha256 of the sidecar's bytes as bare lowercase hex, read through the
   * same fd the fields above were fstat'd from: by `snapshotPreimage` on the
   * restore path (issue #2652) and by `parkCapturedSidecar` on the `fsUnrm`
   * path when the parked inode is a regular file this process can open
   * read-only (issue #2666). Not a member of `SIDECAR_CAPTURE_FIELDS`, which
   * are stat fields every path compares the same way: both install paths
   * compare this key on both passes when a capture carries it. A capture
   * recorded before the key existed has none and stays stat-only, so an older
   * WAL still replays; an `fsRm` capture carries none when the parked file is
   * not a readable regular file and stays stat-only too (issue #2650). A
   * capture that DOES carry the key carries exactly 64 lowercase hex
   * characters; a present `null`, number or malformed string is a corrupt
   * record, refused as `EIDENTITY` on both install paths rather than treated
   * as absent. Only an absent key is legacy. */
  sha256?: string
}

/** The subset that survives the install. A rename bumps the inode's `ctime`, so
 * the post-install re-check compares everything BUT `ctimeNs`; comparing it
 * would refuse every honest restore. Peer of py `INSTALLED_CAPTURE_FIELDS`.
 * The content digest IS compared on that pass as well: the window it exists for
 * is exactly a rewrite between the first read and the rename. */
const INSTALLED_CAPTURE_FIELDS = [
  'dev', 'ino', 'mode', 'nlink', 'size', 'mtimeNs'] as const
const SIDECAR_CAPTURE_FIELDS = [...INSTALLED_CAPTURE_FIELDS, 'ctimeNs'] as const

/** The capture key holding the sha256 of a sidecar's bytes; peer of py
 * `SIDECAR_DIGEST_FIELD`. Written as 64 lowercase hex characters, the spelling
 * `SHA256_HEX` already pins for the pinned-read surface. */
const SIDECAR_DIGEST_FIELD = 'sha256' as const

/** The sha256 of the bytes readable through `fd`, from byte 0 and with an
 * explicit position so the fd's own offset does not matter. One full read; the
 * callers either just wrote the whole file through this fd (`snapshotPreimage`),
 * just opened it on the sidecar they are about to check (the two install
 * passes), or opened the parked inode `O_NOFOLLOW` to re-read the bytes the
 * capture recorded (`parkedDigest`). The digest names the inode whose stat
 * fields were taken, not a name that may have been swapped since. Peer of py
 * `_sha256_of_fd`. */
function sha256OfFd(fd: number): string {
  const digest = createHash('sha256')
  const buffer = Buffer.allocUnsafe(1 << 20)
  let offset = 0
  for (;;) {
    const read = fs.readSync(fd, buffer, 0, buffer.length, offset)
    if (read === 0) break
    digest.update(buffer.subarray(0, read))
    offset += read
  }
  return digest.digest('hex')
}

/** The captured identity of one sidecar inode. A READ of an already-taken stat,
 * so it reaches no syscall of its own. The content digest is added by the
 * callers that hold the sidecar's bytes open: `snapshotPreimage`, which just
 * wrote them, and `parkCapturedSidecar`, which can open the parked inode
 * read-only. */
function captureOf(st: fs.BigIntStats): SidecarCapture {
  return {
    dev: String(st.dev),
    ino: String(st.ino),
    mode: String(st.mode),
    nlink: String(st.nlink),
    size: String(st.size),
    mtimeNs: String(st.mtimeNs),
    ctimeNs: String(st.ctimeNs),
  }
}

function rawSnapshotPreimage(handle: WriteHandle): string {
  const directory = preimageDir()
  const dst = freshSidecar(directory, 'pre')
  let out = -1
  try {
    assertRealDirChain(directory)
    out = fs.openSync(
      dst,
      fs.constants.O_RDWR | fs.constants.O_CREAT | fs.constants.O_EXCL
      | O_NOFOLLOW,
      0o600,
    )
    const buffer = Buffer.allocUnsafe(1 << 20)
    let offset = 0
    for (;;) {
      const read = fs.readSync(handle.fd, buffer, 0, buffer.length, offset)
      if (read === 0) break
      let written = 0
      while (written < read) {
        written += fs.writeSync(out, buffer, written, read - written,
          offset + written)
      }
      offset += read
    }
    fs.fchmodSync(out, handle.mode)
    fs.futimesSync(out, handle.atimeMs / 1000, handle.mtimeMs / 1000)
    // capture the snapshot's own identity LAST, after the copy and after the
    // mode/mtime restoration, so what is recorded is the sidecar as it is left
    // behind (issue #1016). Read from the fd that wrote it, never by reopening
    // the name. The inverse re-checks the file it installs against this. The
    // content digest is read through that SAME fd (issue #2652), so it names
    // the inode the stat fields were taken from.
    const capture = captureOf(fs.fstatSync(out, { bigint: true }))
    capture[SIDECAR_DIGEST_FIELD] = sha256OfFd(out)
    handle.capture = capture
  } catch (e) {
    if (out >= 0) {
      // The sidecar was created but never reached `handle.preimage`, so
      // `discardWrite` (which removes what the handle records) cannot clean it
      // up: an ESNAPSHOT, from a failed copy, fchmod/futimes, fstat or digest,
      // would otherwise leave the old-content copy inside the workspace root
      // for the rest of the session. Remove it while the fd still holds it, and
      // only while the name still resolves to that inode, so a lost race never
      // deletes a file this call did not create. Best effort: the snapshot
      // refusal is the failure the caller must see, not this cleanup.
      try {
        if (leafIsFd(out, dst)) removeConfined(dst)
      } catch {
        // leave the sidecar rather than mask the ESNAPSHOT below
      }
      fs.closeSync(out)
    }
    const message = (e as { message?: string })?.message ?? String(e)
    throw new FsOpError(
      'ESNAPSHOT',
      `could not snapshot the write target's preimage (${message}), so the `
      + 'write would not be reversible and was refused before any byte was '
      + 'written; retry, or write to a path no other writer is racing',
      handle.real,
    )
  }
  fs.closeSync(out)
  handle.preimage = dst
  return dst
}

/** `rename(src, dst)` with both parents chain-checked immediately before the
 * call. Both endpoints must already have come from a family 1-3 guard.
 *
 * POSIX `rename` does not follow a symlink at either LEAF, so the leaves are
 * safe; an intermediate directory component swapped between the chain check and
 * the call is the residual node cannot close (no `renameat`). A missing source
 * is `ENOENT`, the caller decides whether that is an error or an idempotent
 * replay. */
function rawReplaceConfined(srcReal: string, dstReal: string): void {
  const [srcParent] = splitLeaf(srcReal)
  const [dstParent] = splitLeaf(dstReal)
  try {
    assertRealDirChain(srcParent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    throw new FsOpError('ENOENT', 'no such file', srcReal)
  }
  try {
    assertRealDirChain(dstParent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    throw new FsOpError('ENOENT', 'parent directory does not exist', dstReal)
  }
  try {
    fs.renameSync(srcReal, dstReal)
  } catch (e) {
    if (errnoCode(e) === 'ENOENT') {
      throw new FsOpError('ENOENT', 'no such file', srcReal)
    }
    throw e
  }
}

/** Install an inverse's sidecar over its target, but only while the sidecar is
 * still demonstrably the file that was captured (issue #1016). Peer of py
 * `install_captured_sidecar`.
 *
 * The inverse-path member of the family the forward path already has: the write
 * receipts bind facts to the ORIGINAL held descriptor and `confirmLanded`
 * re-establishes the written inode's identity afterwards. Nothing bound what a
 * restore INSTALLS. A snapshot sits in the preimage directory for the whole
 * life of the activation, and `resolveSidecar` proves only that a path names a
 * sidecar slot this workspace owns, not that the file in that slot is still the
 * snapshot that was taken. So a same-UID writer could rewrite it, swap it for
 * another inode, or hardlink it out, and the inverse would install the result
 * and report a clean reversal.
 *
 * Checks on the way in and again on the installed result: a regular file
 * (`EOUTSIDE`), one link (`EMULTILINK`, the control the forward
 * `openConfinedWrite` applies to its target), an unchanged captured identity
 * (`EIDENTITY`), and an unchanged content digest (`EIDENTITY`, issue #2652).
 * The second pass is what closes the window between the first check and the
 * rename, which is by NAME, exactly as `confirmLanded` re-establishes the
 * forward write rather than trusting its pre-syscall check; it drops `ctimeNs`,
 * which the rename legitimately bumps, but compares the digest again: the
 * window that pass exists for is exactly a rewrite between the first read and
 * the rename, so the installed bytes are read and hashed once more.
 *
 * The stat stamps alone are not enough. A same-size rewrite inside a single
 * inode timestamp tick leaves all seven fields equal, so on a coarse clock the
 * sidecar could be rewritten and installed while every stat comparison passed
 * (issue #2652, the ts peer of #2647). The digest does not depend on clock
 * resolution, and the bytes are read through the same fd the stat came from.
 * A capture with no `sha256` (a durable record written before the digest
 * existed) is compared stat-only and still restores, so an older WAL is not
 * stranded. A capture that carries the key must carry exactly 64 lowercase hex
 * characters: a present `null`, number, list or malformed string is a corrupt
 * record, refused as `EIDENTITY` before the read rather than compared
 * stat-only, because dropping the digest would drop the one check that does not
 * depend on the clock.
 *
 * A refusal THROWS, which the teardown loop records as `restore-residue` — the
 * outcome item 243 rule 6 already defines for an inverse that cannot complete.
 * The direction is deliberate: a sidecar that cannot be shown to be the
 * captured one is reported as residue rather than silently installed. A witness
 * carrying no capture (a durable record written before this check existed) still
 * gets the two caller-independent checks; refusing every such replay would
 * strand a recoverable WAL. */
function rawInstallCapturedSidecar(
  srcReal: string, dstReal: string,
  capture: SidecarCapture | null | undefined,
): void {
  const observe = (real: string, what: string, sentence: string,
    noun: string):
    { capture: SidecarCapture; digest: string | null } => {
    const [parent] = splitLeaf(real)
    try {
      assertRealDirChain(parent)
    } catch (e) {
      if (e instanceof FsOpError) throw e
      throw new FsOpError(
        'ERACE', `the ${what}'s directory disappeared mid-inverse`, real)
    }
    let fd = -1
    try {
      fd = fs.openSync(real, fs.constants.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
    } catch (e) {
      const code = errnoCode(e)
      if (code === 'ELOOP' || code === 'ENOTDIR') {
        throw new FsOpError(
          'EOUTSIDE', `the ${what} may not be a symlink`, real)
      }
      throw new FsOpError(
        'ERACE',
        `the ${what} disappeared mid-inverse, so the reversal cannot be shown `
        + 'to have installed what was captured',
        real,
      )
    }
    try {
      const st = fs.fstatSync(fd, { bigint: true })
      if (!st.isFile()) {
        throw new FsOpError(
          'EOUTSIDE', `the ${what} must be a regular file`, real)
      }
      if (st.nlink !== 1n) {
        throw new FsOpError(
          'EMULTILINK',
          `the ${what} is linked from a second name (${st.nlink} links), so `
          + 'installing it would hand a live alias to whoever holds the other '
          + 'name',
          real,
        )
      }
      // A capture that carries the digest key must carry exactly 64 lowercase
      // hex characters. A present `null`, number or malformed string is a
      // corrupt record, refused here rather than silently compared stat-only:
      // the digest is the one check that does not depend on the inode clock, so
      // dropping it is the downgrade the key exists to close. Only an ABSENT
      // key is the legacy record and keeps the stat-only behaviour (D10). The
      // check runs after the type and link-count refusals, before the size
      // comparison and the read, so a malformed record pays no read.
      const expected = capture?.[SIDECAR_DIGEST_FIELD]
      if (expected !== undefined) {
        refuseMalformedDigest(expected, real, sentence, noun)
      }
      // A capture always records `size` (`captureOf`), and this is the fstat of
      // the same fd the digest read below would use, so a size that differs is
      // already a refusal: the sidecar grew or shrank, and the reversal cannot
      // install what was captured. Refuse it HERE, before the read, so a grown
      // sidecar is not read in full on every restore attempt (issue #2652).
      // `rename` preserves size, so the post-install pass can compare it too.
      // A capture carrying no `size` stays stat-only, like one with no digest.
      const expectedSize = capture?.size
      if (typeof expectedSize === 'string'
        && expectedSize !== String(st.size)) {
        throw new FsOpError(
          'EIDENTITY',
          `the ${what} is not the captured preimage (size differs), so the `
          + 'reversal was refused before reading it rather than install a file '
          + 'that is not the captured preimage',
          real,
        )
      }
      // read the bytes through the SAME fd the stat came from, after the type
      // and link-count refusals, and only when the capture carries the digest
      // key. An ABSENT key is the legacy capture (or none at all): stat-only by
      // contract, so it pays no read and cannot be newly refused by one; a
      // present key is a bare 64-lowercase-hex string by now, and one that
      // cannot be re-read fails closed rather than downgrading the comparison
      // (issue #2652).
      let digest: string | null = null
      if (typeof expected === 'string') {
        try {
          digest = sha256OfFd(fd)
        } catch {
          throw new FsOpError(
            'ERACE',
            `the ${what} could not be re-read to check the content digest `
            + 'recorded at snapshot time, so the reversal cannot be shown to '
            + 'install what was captured',
            real,
          )
        }
      }
      return { capture: captureOf(st), digest }
    } finally {
      fs.closeSync(fd)
    }
  }
  const refuse = (observed: SidecarCapture,
    fields: readonly (keyof SidecarCapture)[],
    real: string, sentence: string, digest?: string | null): void => {
    if (capture === null || capture === undefined) return
    const drifted = fields.filter((f) => capture[f] !== undefined
      && capture[f] !== observed[f])
    // compared only when both sides carry one: the digest is read only for a
    // capture that carries the key, and a present key was validated as 64
    // lowercase hex in `observe`, so a malformed value is refused there and
    // only an ABSENT key is stat-only. This is the preimage path; the parked
    // sidecar compares its digest in `rawInstallParkedSidecar`.
    const expected = capture[SIDECAR_DIGEST_FIELD]
    if (digest !== null && digest !== undefined
      && typeof expected === 'string' && digest !== expected) {
      drifted.push(SIDECAR_DIGEST_FIELD)
    }
    if (drifted.length > 0) {
      throw new FsOpError(
        'EIDENTITY',
        `${sentence} (${drifted.join(', ')} differ); the reversal was refused `
        + 'rather than install a file that is not the captured preimage',
        real,
      )
    }
  }
  const before = observe(srcReal, 'preimage sidecar',
    'the preimage sidecar changed since it was captured', 'the captured preimage')
  refuse(before.capture, SIDECAR_CAPTURE_FIELDS, srcReal,
    'the preimage sidecar changed since it was captured', before.digest)
  replaceConfined(srcReal, dstReal)
  const after = observe(dstReal, 'restored target',
    'the restored target is not the captured preimage', 'the captured preimage')
  refuse(after.capture, INSTALLED_CAPTURE_FIELDS, dstReal,
    'the restored target is not the captured preimage', after.digest)
}

/** `lstat` of `real` with the parent chain checked, refusing a symlink. The
 * `unrm` peer of `rawInstallCapturedSidecar`'s `observe` (issue #1038), and the
 * ts peer of py `_parked_stat`.
 *
 * The preimage side asserts two constants about its sidecar, a regular file
 * with one link, because `snapshotPreimage` created that file and knows what it
 * made. The garbage sidecar is the CALLER's own file, moved into the slot by a
 * rename: `fsRm` parks a directory as readily as a file, parks a file that
 * already carried a second hardlink, and parks a file whose mode denies read.
 * Those facts are recorded by `parkCapturedSidecar` and checked against the
 * record in `refuseSubstitutedKind`; asserting them as constants would refuse an
 * honest reversal, which is over-refusal rather than hardening.
 *
 * One statement is constant: `fsRm` never parks a symlink, because
 * `resolveWithin` realpaths the leaf before the rename, so a symlink in the slot
 * is a substitution and gets the same `EOUTSIDE`. The stat is an `lstat` rather
 * than an open for the permission reason above: opening a write-only file to
 * check it would refuse a reversal `fsRm` accepted. */
function parkedStat(real: string, what: string): fs.BigIntStats {
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    throw new FsOpError(
      'ERACE', `the ${what}'s directory disappeared mid-inverse`, real)
  }
  let st: fs.BigIntStats
  try {
    st = fs.lstatSync(real, { bigint: true })
  } catch {
    throw new FsOpError(
      'ERACE',
      `the ${what} disappeared mid-inverse, so the reversal cannot be shown `
      + 'to have installed what was captured',
      real,
    )
  }
  if (st.isSymbolicLink()) {
    throw new FsOpError('EOUTSIDE', `the ${what} may not be a symlink`, real)
  }
  return st
}

/** The sha256 of a parked inode's bytes as bare lowercase hex, or null when the
 * inode cannot be opened for reading (issue #2666). Peer of py `_parked_digest`.
 *
 * The parent chain is re-walked and the leaf is opened `O_NOFOLLOW`, for the
 * same reason `parkedStat` uses `lstat` there: `fsRm` parks the caller's own
 * file, so the leaf may be a directory, a file that already carried a second
 * link, or a file whose mode denies read, and only a regular file this process
 * can open `O_RDONLY` gets a digest. A non-regular inode or an open/read
 * refusal is null. The bytes are read from offset 0 through the SAME fd that
 * was fstat'd, never by reopening the name.
 *
 * The two callers read null differently and deliberately. `park` omits the
 * key only when the parked inode is not a readable regular file, because
 * refusing an honest `fsRm` of a directory or of a write-only file is
 * over-refusal; a readable regular file is digested, and a second link does
 * not stop it being one, so a hardlinked parked file is digested and
 * compared too. `install` fails closed, because a capture that RECORDED a
 * digest says the file was readable when it was parked, so not being able to
 * re-read it now is drift, never a reason to fall back to the stat fields a
 * same-tick rewrite hides. A capture with no key is a legacy record and
 * keeps the stat-only comparison, so it still replays. */
function parkedDigest(real: string, what: string): string | null {
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    throw new FsOpError(
      'ERACE', `the ${what}'s directory disappeared mid-inverse`, real)
  }
  let fd = -1
  try {
    fd = fs.openSync(real, fs.constants.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
  } catch {
    return null
  }
  try {
    if (!fs.fstatSync(fd, { bigint: true }).isFile()) return null
    return sha256OfFd(fd)
  } catch {
    return null
  } finally {
    fs.closeSync(fd)
  }
}

/** The file-type bits of a `mode`, as a string, so an observed `BigIntStats`
 * mode and a recorded decimal-string one compare the same way. */
function fileTypeOf(mode: string): string {
  return String(BigInt(mode) & 0xf000n)
}

/** The two refusals the preimage side states as constants, stated against the
 * capture instead (issue #1038): a different file TYPE than what was parked is
 * `EOUTSIDE`, and MORE links than it was parked with is `EMULTILINK` — a name
 * linked to the sidecar since the park is a live alias whoever holds the other
 * name keeps after the rename. A witness with no capture has nothing to compare
 * against and keeps only `parkedStat`'s symlink refusal. Peer of py
 * `_refuse_substituted_kind`. */
function refuseSubstitutedKind(
  observed: SidecarCapture, capture: SidecarCapture | null | undefined,
  real: string, what: string,
): void {
  if (capture === null || capture === undefined) return
  if (capture.mode !== undefined
    && fileTypeOf(observed.mode) !== fileTypeOf(capture.mode)) {
    throw new FsOpError(
      'EOUTSIDE',
      `the ${what} is not the kind of file that was parked, so the reversal `
      + 'was refused rather than install it over the target',
      real,
    )
  }
  if (capture.nlink !== undefined
    && BigInt(observed.nlink) > BigInt(capture.nlink)) {
    throw new FsOpError(
      'EMULTILINK',
      `the ${what} is linked from a name it was not parked with `
      + `(${observed.nlink} links now, ${capture.nlink} when it was parked), `
      + 'so installing it would hand a live alias to whoever holds the other '
      + 'name',
      real,
    )
  }
}

/** Compare `observed` against a recorded `capture` over `fields`, or do nothing
 * when the witness recorded none. Peer of py `_refuse_drifted_identity`. */
function refuseDriftedIdentity(
  observed: SidecarCapture, capture: SidecarCapture | null | undefined,
  fields: readonly (keyof SidecarCapture)[], real: string, sentence: string,
  noun: string,
): void {
  if (capture === null || capture === undefined) return
  const drifted = fields.filter((f) => capture[f] !== undefined
    && capture[f] !== observed[f])
  if (drifted.length > 0) {
    throw new FsOpError(
      'EIDENTITY',
      `${sentence} (${drifted.join(', ')} differ); the reversal was refused `
      + `rather than install a file that is not ${noun}`,
      real,
    )
  }
}

/** Refuse a recorded `sha256` that is PRESENT but not a bare 64-lowercase-hex
 * string. `null`, a number, a list, an uppercase digest and a short string are
 * all corrupt records of the same kind, and the peer of the digest arm of py
 * `_refuse_drifted_identity` on the restore and `unrm` install paths.
 *
 * Only an ABSENT key is legacy. Treating a present `null` as absent would let a
 * writer who can rewrite the record downgrade the sidecar check to stat-only,
 * which is exactly the fail-open the key exists to close, so the caller tests
 * presence with `undefined` and routes every present value here. */
function refuseMalformedDigest(
  recorded: unknown, real: string, sentence: string, noun: string,
): void {
  if (typeof recorded !== 'string' || !SHA256_HEX.test(recorded)) {
    throw new FsOpError(
      'EIDENTITY',
      `${sentence} (the recorded sha256 is not 64 lowercase hex, so the `
      + `capture is malformed); the reversal was refused rather than install `
      + `a file that is not ${noun}`,
      real,
    )
  }
}

/** Compare the parked file's current bytes to the digest `parkCapturedSidecar`
 * recorded, or do nothing when the capture carries no key at all (issue #2666).
 * Peer of py `_refuse_drifted_digest`.
 *
 * A capture with no `sha256` key is a record written before the key existed (a
 * durable record replayed by `revl recover`) and keeps the stat-only behaviour,
 * exactly as `refuseDriftedIdentity` does for a witness that carries no capture
 * at all. When the key IS present, even as `null`, a mismatch, an unreadable
 * file, or a value that is not a bare lowercase hex string (a non-string shape
 * included) is `EIDENTITY`: the point of the key is to catch the same-tick
 * rewrite the stat fields cannot see, so falling back to stat-only would admit
 * the very file it exists to refuse.
 *
 * Named separately, like `refuseDriftedIdentity`, so the pre-rename and
 * post-rename passes of `rawInstallParkedSidecar` state the same comparison
 * once rather than inlining two subtly different ones. It is deliberately NOT
 * shared with the `restore` path: the preimage sidecar is a file this module
 * created and can always read, while the parked file is the caller's own and
 * may not be readable at all. */
function refuseDriftedDigest(
  real: string, capture: SidecarCapture | null | undefined, what: string,
  sentence: string, noun: string,
): void {
  if (capture === null || capture === undefined) return
  const recorded = capture.sha256
  if (recorded === undefined) return
  refuseMalformedDigest(recorded, real, sentence, noun)
  const observed = parkedDigest(real, what)
  if (observed === null) {
    throw new FsOpError(
      'EIDENTITY',
      `${sentence} (the recorded sha256 could not be re-read); the reversal `
      + `was refused rather than install a file that is not ${noun}`,
      real,
    )
  }
  if (observed !== recorded) {
    throw new FsOpError(
      'EIDENTITY',
      `${sentence} (sha256 differs); the reversal was refused rather than `
      + `install a file that is not ${noun}`,
      real,
    )
  }
}

/** Park `srcReal` in the garbage slot `dstReal` and return the parked inode's
 * captured identity (issue #1038). Peer of py `park_captured_sidecar`.
 *
 * The forward half of the `fsUnrm` check, and the `fsRm` peer of what
 * `snapshotPreimage` records for `fsRestore`. `fsWrite` has a held descriptor to
 * capture from; `fsRm` has none, because its sidecar is not a copy it made but
 * the removed file itself, moved by a rename. So the capture is taken right
 * after the rename, on the fresh `O_EXCL`-unique leaf inside the chain-checked
 * garbage directory, and it records the stamps AS THE PARK LEFT THEM: a rename
 * bumps the inode's `ctime`, so capturing before it would record a `ctimeNs` no
 * honest sidecar could still have.
 *
 * When the parked inode is a regular file that opens `O_RDONLY`, the capture
 * also carries `sha256`, the bare lowercase hex digest of its bytes (issue
 * #2666). The seven stat fields cannot see a same-length in-place rewrite on a
 * filesystem whose inode clock has not ticked; the digest can. Every other
 * parked kind, and a file whose mode denies read, stays stat-only, because
 * `parkedDigest` cannot read it and `fsRm` honestly accepts it. The key is
 * additive JSON: the witness shape does not change, and an install that
 * predates the key ignores it. */
function rawParkCapturedSidecar(
  srcReal: string, dstReal: string,
): SidecarCapture {
  replaceConfined(srcReal, dstReal)
  const capture = captureOf(parkedStat(dstReal, 'garbage sidecar'))
  if ((BigInt(capture.mode) & 0xf000n) === 0x8000n) {
    const digest = parkedDigest(dstReal, 'garbage sidecar')
    if (digest !== null) capture.sha256 = digest
  }
  return capture
}

/** Install `fsRm`'s garbage sidecar back over its target, but only while the
 * sidecar is still demonstrably the file that was parked (issue #1038). Peer of
 * py `install_parked_sidecar`, and of `rawInstallCapturedSidecar` on the
 * preimage side (issue #1016).
 *
 * The gap is identical and reached through a separate witness and a separate
 * inverse: `resolveSidecar` proves the SLOT is a garbage sidecar this workspace
 * owns, and nothing about the FILE sitting in it. A parked file lives in
 * `.revl-fs-garbage` for the whole life of an activation, so a same-UID writer
 * inside the workspace has that window to rewrite it in place, swap it for
 * another inode with the same bytes, link a second name to it, or replace it
 * with something that is not a file. The inverse then renamed the result over
 * the target and the abort reported a clean, residue-free reversal.
 *
 * The same three stat refusals as the preimage side, with the same codes:
 * `EOUTSIDE` for a symlink or a different file type, `EMULTILINK` for a link
 * added since the park, `EIDENTITY` for drifted `(dev, ino)` or `mode`/`size`/
 * `mtimeNs`/`ctimeNs`. The one difference is where the type and link-count
 * expectations come from: the preimage sidecar is a file this module created,
 * so they are constants there; the garbage sidecar is the caller's own file, so
 * they are facts `parkCapturedSidecar` recorded and are compared against the
 * record. That is the difference between refusing a substitution and refusing
 * an honest `fsRm` of a directory or of an already-hardlinked file.
 *
 * The stamps are not enough on a filesystem whose inode clock is coarse
 * relative to the write (issues #2652, #2666): a same-length in-place rewrite
 * can leave all seven fields identical. So when the capture carries the
 * `sha256` `parkCapturedSidecar` recorded, the parked bytes are hashed through
 * an `O_NOFOLLOW` descriptor and compared on BOTH passes, before and after the
 * rename, with `EIDENTITY` on a mismatch. A recorded digest that cannot be
 * re-read is the same refusal: the check never falls back to stat-only. A
 * capture that carries the key must carry exactly 64 lowercase hex characters,
 * so a present `null`, number or malformed string is `EIDENTITY` too; it is a
 * corrupt record, not an absent key. A capture with no `sha256` at all (a
 * record written before the key existed, or a parked inode that is not a
 * readable regular file) keeps the stat-only behaviour, so a legacy WAL still
 * replays and an honest `fsRm` of a directory or of a write-only file still
 * installs. A parked hardlinked file that is readable is still a readable
 * regular file, so it carries a digest and both passes compare it.
 *
 * The check runs again on the INSTALLED result, because the rename is by name,
 * exactly as `rawInstallCapturedSidecar` re-checks; the second pass drops
 * `ctimeNs`, which the rename legitimately bumps, but compares the digest
 * again: the window that pass exists for is exactly a rewrite between the first
 * read and the rename.
 *
 * A refusal THROWS, which the teardown loop records as `restore-residue` — the
 * outcome item 243 rule 6 already defines for an inverse that cannot complete.
 * A sidecar that cannot be shown to be the parked one is reported as residue
 * rather than silently installed. A witness carrying no capture (a durable
 * record written before this key existed) keeps the symlink refusal and still
 * installs; refusing every such replay would strand a recoverable WAL. */
function rawInstallParkedSidecar(
  srcReal: string, dstReal: string,
  capture: SidecarCapture | null | undefined,
): void {
  const before = captureOf(parkedStat(srcReal, 'garbage sidecar'))
  refuseSubstitutedKind(before, capture, srcReal, 'garbage sidecar')
  refuseDriftedIdentity(
    before, capture, SIDECAR_CAPTURE_FIELDS, srcReal,
    'the garbage sidecar changed since it was parked', 'the parked file')
  refuseDriftedDigest(
    srcReal, capture, 'garbage sidecar',
    'the garbage sidecar changed since it was parked', 'the parked file')
  replaceConfined(srcReal, dstReal)
  const after = captureOf(parkedStat(dstReal, 'unremoved target'))
  refuseSubstitutedKind(after, capture, dstReal, 'unremoved target')
  refuseDriftedIdentity(
    after, capture, INSTALLED_CAPTURE_FIELDS, dstReal,
    'the unremoved target is not the parked file', 'the parked file')
  refuseDriftedDigest(
    dstReal, capture, 'unremoved target',
    'the unremoved target is not the parked file', 'the parked file')
}

/** `unlink` with the parent chain-checked. A missing target is a no-op: an
 * inverse must be idempotent on replay (item 243 rule 5). `unlink` does not
 * follow a symlink at the leaf, so a planted link is removed, never traversed. */
function rawRemoveConfined(real: string): void {
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof ConfinementError) throw e
    return
  }
  try {
    fs.unlinkSync(real)
  } catch (e) {
    const code = errnoCode(e)
    if (code !== 'ENOENT' && code !== 'ENOTDIR') throw e
  }
}

/** `mkdir` with the parent chain-checked. */
function rawMkdirConfined(real: string): void {
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof FsOpError) throw e
    throw new FsOpError('ENOENT', 'parent directory does not exist', real)
  }
  try {
    fs.mkdirSync(real)
  } catch (e) {
    if (errnoCode(e) === 'EEXIST') {
      throw new FsOpError('EEXIST', 'path already exists', real)
    }
    throw e
  }
}

/** `rmdir` with the parent chain-checked, iff the directory is still empty.
 * Total and idempotent: a missing or non-empty directory is left as-is, never a
 * throw, `rmdir_if_empty` must never delete a directory the activation (or a
 * concurrent writer) populated. */
function rawRmdirConfined(real: string): void {
  const [parent] = splitLeaf(real)
  try {
    assertRealDirChain(parent)
  } catch (e) {
    if (e instanceof ConfinementError) throw e
    return
  }
  try {
    fs.rmdirSync(real)
  } catch {
    /* non-empty, missing, or not a directory: leave as-is */
  }
}

/** Does `real` name something (a dangling symlink included)? A READ, used by
 * the entry points for their `ENOENT`/`EEXIST` pre-checks and for an inverse's
 * idempotent no-op. It decides nothing about confinement, the mutation that
 * follows re-establishes what it can regardless of what this said, so a lost
 * race here costs an error message, never an escape. */
function rawLexistsConfined(real: string): boolean {
  return nameIdentity(real) !== null
}

/** Is `real` a directory? A READ, the peer of `rawLexistsConfined`, and the only
 * observation `stdlib/fs.rvl`'s `is_dir` needs beyond it.
 *
 * `real` is a path a family 1-3 guard already resolved, so this follows no
 * symlink the membership test has not already seen: `resolveWithin` realpaths
 * every existing component INCLUDING the leaf, so what arrives here is
 * symlink-canonical and inside the root. Like `rawLexistsConfined` it decides
 * nothing about confinement, and a lost race costs a stale answer, never an
 * escape.
 *
 * `statSync(...).isDirectory()` follows symlinks, which is what py's
 * `os.path.isdir` does; the two tiers must answer the same question. Total on
 * its own (a stat error answers false) and total again through `makeTotal`. */
function rawIsDirConfined(real: string): boolean {
  try {
    return fs.statSync(real).isDirectory()
  } catch {
    return false
  }
}

// ---------------------------------------------------------------------------
// disk-identity queries: same file / containment, decided by (dev, ino)
// ---------------------------------------------------------------------------
// `same_file`/`relation` on `stdlib/fs.rvl` answer "do these two spellings
// name the same thing on disk?" A lexical comparison of resolved strings misses
// the cases an operator grant actually meets: a symlink, `/var` against
// `/private/var`, `..` through a link, a case-only difference on a
// case-insensitive volume, a bind mount, a hard link. So the answer is walked
// from file identity instead: strict-realpath each spelling (every existing
// component resolved, so links and `..`-through-a-link are canonicalized), then
// stat each prefix of the result from the filesystem root down and compare
// the `dev:ino` chains. A case-only difference on a case-insensitive volume
// stats to the same inode; a bind mount and a hard link share the leaf's
// inode; a symlink spelling collapses in realpath. What cannot be decided is
// refused with a named `FsOpError` — a dangling link, a missing path, an
// unreadable component — and never answered `Disjoint`. Peer of py
// `_identity_chain`/`same_file_identity`/`path_relation`.
//
// These two are READ helpers in the enumeration (so an entry point may call them
// and they are total), but they are NOT confined to the workspace root: the
// grant check compares a candidate directory against paths outside any session
// jail (the application's state directory, the home directory, the filesystem
// root). They observe identity only, never content, and their refusals name
// the caller's own spelling, never a resolved target.

/** The `dev:ino` of `p` as one comparable string. A READ. */
function identityOf(p: string, spelled: string): string {
  try {
    const st = fs.statSync(p)
    return `${st.dev}:${st.ino}`
  } catch (e) {
    // the message carries the code only: node's own message embeds the resolved
    // path, and a refusal names the caller's spelling, never the resolved one
    throw new FsOpError(
      errnoCode(e),
      `a component of the resolved path cannot be stat'ed (${errnoCode(e)})`,
      sanitized(spelled))
  }
}

/** The `dev:ino` of every component of `spelled`'s strict realpath, from the
 * filesystem root down to the leaf. Throws `FsOpError` (ENOENT for a missing
 * path or a dangling link, ELOOP for a link loop, EACCES for an unreadable
 * component, EINVAL for a NUL) naming the caller's spelling. Peer of py
 * `_identity_chain`. */
function identityChain(spelled: string): string[] {
  refuseUnusablePath(spelled)
  const abs = path.resolve(spelled)
  let real: string
  try {
    real = fs.realpathSync.native(abs)
  } catch (e) {
    const code = errnoCode(e)
    if (code === 'ENOENT') {
      let dangling = false
      try {
        dangling = fs.lstatSync(abs).isSymbolicLink()
      } catch {
        dangling = false
      }
      if (dangling) {
        // the message carries no path: node's own message embeds the
        // resolved realpath, and a refusal names the caller's spelling only
        throw new FsOpError(
          'ENOENT',
          'dangling symlink: its target does not exist (ENOENT)',
          sanitized(spelled))
      }
    }
    throw new FsOpError(code, `path cannot be resolved (${code})`,
      sanitized(spelled))
  }
  // the realpath'd spelling has no symlink components left, so stat'ing each
  // prefix follows nothing new; a component that vanished or was swapped
  // mid-walk is the lost race this observation honestly cannot close, and it
  // throws rather than answering.
  const ids: string[] = []
  let cur = path.parse(real).root
  ids.push(identityOf(cur, spelled))
  for (const part of pathComponents(real)) {
    if (part === '') continue
    cur = path.join(cur, part)
    ids.push(identityOf(cur, spelled))
  }
  return ids
}

/** Do `a` and `b` name the same file on disk, whatever the spelling? A READ:
 * the leaf `dev:ino` of each strict-realpath'd chain, compared. True for a
 * symlinked spelling, `/var` against `/private/var`, a case-only difference on
 * a case-insensitive volume, a bind mount and a hard link — every case a
 * lexical string comparison misses. Total through `makeTotal`; a missing or
 * dangling path is a named `FsOpError`, never a `false`. */
function rawSameFileIdentity(a: string, b: string): boolean {
  const chainA = identityChain(a)
  const chainB = identityChain(b)
  return chainA[chainA.length - 1] === chainB[chainB.length - 1]
}

/** How `a` and `b` relate on disk: 'same', 'contains' (`a` is an ancestor
 * directory of `b`), 'within' (`b` is an ancestor directory of `a') or
 * 'disjoint'. Decided by identity along each path's resolved ancestry, so it
 * holds for every spelling that names the same files. 'disjoint' is answered
 * only when both chains were fully walked and share no prefix beyond the common
 * ancestors; any failure throws instead. Total through `makeTotal`. */
function rawPathRelation(a: string, b: string): string {
  const chainA = identityChain(a)
  const chainB = identityChain(b)
  if (chainA[chainA.length - 1] === chainB[chainB.length - 1]) return 'same'
  let common = 0
  for (let i = 0; i < Math.min(chainA.length, chainB.length); i++) {
    if (chainA[i] !== chainB[i]) break
    common++
  }
  if (common === chainA.length) return 'contains'
  if (common === chainB.length) return 'within'
  return 'disjoint'
}

/** An asset digest is a sha256 written as 64 lowercase hex characters, the
 * spelling `src/revl/hostref.py` pins into the handle at compile time. Peer of
 * py `_SHA256_HEX`. */
const SHA256_HEX = /^[0-9a-f]{64}$/

/** The bytes of `real` as text, and ONLY when they hash to `expectedSha256`. A
 * READ helper (item 459 F6), peer of py `read_pinned_confined`.
 *
 * The one helper on this surface that yields file CONTENT rather than a fact
 * about a name, so it is written as the narrowest shape that serves a runtime
 * asset load and nothing wider:
 *
 * - `real` is a path a family 1-3 guard already resolved, and the parent chain
 *   is re-walked (`assertRealDirChain`) before the open. The LEAF is opened
 *   `O_NOFOLLOW` and the content is read from THAT descriptor, never by name,
 *   so a leaf swapped for a symlink after the membership test cannot be
 *   followed: the OPEN refuses (`ELOOP` -> `EOUTSIDE`) rather than the read
 *   happening through the link. The fd must then still BE the name (`leafIsFd`,
 *   the `(dev, ino)` identity check `openConfinedWrite` already applies to the
 *   write direction), so the check-to-read window the py directory-fd walk
 *   closes is closed here too. The residual is the intermediate DIRECTORY
 *   component swapped during the open, which node's absent `*at()` family
 *   cannot close and which is stated at the top of this module;
 * - a non-regular file is refused (`ENOTFILE`) before a byte is read, and the
 *   `O_NONBLOCK` open is what keeps a fifo from hanging the reader before that
 *   check can run;
 * - a digest mismatch returns NOTHING, not the bytes, not their length, not a
 *   prefix, so the compile-time pin item 459 F1 puts in the handle is ENFORCED
 *   by the runtime read rather than weakened by it;
 * - a malformed expected digest is refused (`EINVAL`) BEFORE the open, so a
 *   caller cannot opt out of the pin by passing an empty string. */
function rawReadPinnedConfined(real: string, expectedSha256: string): string {
  if (typeof expectedSha256 !== 'string' || !SHA256_HEX.test(expectedSha256)) {
    throw new FsOpError(
      'EINVAL',
      'expected digest is not a sha256 written as 64 lowercase hex characters; '
      + 'a pinned read cannot be asked to skip the pin',
      sanitized(real))
  }
  const [parent] = splitLeaf(real)
  assertRealDirChain(parent)
  let fd = -1
  try {
    fd = fs.openSync(real, fs.constants.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
  } catch (e) {
    const code = errnoCode(e)
    if (code === 'ELOOP' || code === 'ENOTDIR') {
      throw new ConfinementError(
        'EOUTSIDE',
        'the pinned read target is a symlink, so the read would leave the '
        + 'session workspace root',
        sanitized(real))
    }
    throw e
  }
  let data: Buffer
  try {
    const st = fs.fstatSync(fd, { bigint: true })
    if (!st.isFile()) {
      throw new FsOpError(
        'ENOTFILE', 'pinned read target is not a regular file', sanitized(real))
    }
    if (!leafIsFd(fd, real)) {
      throw new FsOpError(
        'ERACE',
        'the pinned read target was replaced by a concurrent writer while it '
        + 'was being opened, so the fd and the name have parted',
        sanitized(real))
    }
    data = fs.readFileSync(fd)
  } finally {
    fs.closeSync(fd)
  }
  const actual = Buffer.from(createHash('sha256').update(data).digest('hex'), 'utf8')
  const expected = Buffer.from(expectedSha256, 'utf8')
  if (actual.length !== expected.length || !timingSafeEqual(actual, expected)) {
    throw new FsOpError(
      'EDIGEST',
      'file content does not match the pinned sha256 recorded when the asset '
      + 'was resolved at compile time',
      sanitized(real))
  }
  const text = data.toString('utf8')
  if (Buffer.compare(Buffer.from(text, 'utf8'), data) !== 0) {
    throw new FsOpError(
      'EENCODING', 'file content is not valid UTF-8 text', sanitized(real))
  }
  return text
}

/** The raw bytes of `real`. A READ helper (issue #3456), the content peer of
 * `rawReadPinnedConfined` without the digest pin: `stdlib/fs.rvl`'s
 * `read_bytes` is built from this.
 *
 * The same confined open as `rawReadPinnedConfined` — the parent chain
 * re-walked (`assertRealDirChain`), the leaf opened `O_NOFOLLOW | O_NONBLOCK`,
 * the content read from THAT descriptor, `fstat` refusing a non-regular file
 * (`ENOTFILE`) before a byte is read, `leafIsFd` proving the descriptor still
 * is the name — so the check-to-read window is closed exactly as it is there
 * (the residual intermediate-directory window node cannot close is stated at
 * the top of this module). What distinguishes the failures is the errno the
 * totality wrapper maps: a missing name is `ENOENT`, a name the process cannot
 * read is `EACCES`, so a caller can tell "not there" from "not readable" from
 * a successful read. */
function rawReadBytesConfined(real: string): Uint8Array {
  const [parent] = splitLeaf(real)
  assertRealDirChain(parent)
  let fd = -1
  try {
    fd = fs.openSync(real, fs.constants.O_RDONLY | O_NOFOLLOW | O_NONBLOCK)
  } catch (e) {
    const code = errnoCode(e)
    if (code === 'ELOOP' || code === 'ENOTDIR') {
      throw new ConfinementError(
        'EOUTSIDE',
        'the read target is a symlink, so the read would leave the session '
        + 'workspace root',
        sanitized(real))
    }
    throw e
  }
  try {
    const st = fs.fstatSync(fd, { bigint: true })
    if (!st.isFile()) {
      throw new FsOpError(
        'ENOTFILE', 'read target is not a regular file', sanitized(real))
    }
    if (!leafIsFd(fd, real)) {
      throw new FsOpError(
        'ERACE',
        'the read target was replaced by a concurrent writer while it was '
        + 'being opened, so the fd and the name have parted',
        sanitized(real))
    }
    return new Uint8Array(fs.readFileSync(fd))
  } finally {
    fs.closeSync(fd)
  }
}

/** The bytes of `real` decoded as strict UTF-8. A READ helper (issue #3456),
 * the text peer of `rawReadBytesConfined`: `stdlib/fs.rvl`'s `read_text` is
 * built from this.
 *
 * Same confined open as `rawReadBytesConfined`, so missing (`ENOENT`) and not
 * readable (`EACCES`) answer exactly as they do there. The decode is STRICT:
 * one invalid byte raises `EENCODING` (checked by re-encoding and comparing,
 * the spelling `rawReadPinnedConfined` uses) rather than replacing the byte
 * or answering an empty string, so "not text" is distinguishable from "empty
 * file" (`Ok("")`) and from "not there" — the three confusions a
 * product-rolled `read_text` could not separate (issue #3456). */
function rawReadTextConfined(real: string): string {
  const data = rawReadBytesConfined(real)
  const text = Buffer.from(data).toString('utf8')
  if (Buffer.compare(Buffer.from(text, 'utf8'), Buffer.from(data)) !== 0) {
    throw new FsOpError(
      'EENCODING', 'file content is not valid UTF-8 text', sanitized(real))
  }
  return text
}

/** One entry of a directory listing. Mirrors `stdlib/fs.rvl`'s
 * `DirEntry = { name, kind, inside }`. */
export interface DirEntry {
  name: string
  kind: string
  inside: boolean
}

/** The entries of the directory `real`, one level, sorted by name. A READ
 * helper (issue #3979), peer of py `list_dir_confined`: `stdlib/fs.rvl`'s
 * `list_dir` is built from this.
 *
 * Node has no `fdopendir`, so the listing itself is read by name. What holds
 * it to the directory the membership test admitted:
 *
 *   * every component from the root down to `real` is walked
 *     (`assertRealDirChain`), refusing a symlinked component by type;
 *   * `real` is then opened `O_DIRECTORY | O_NOFOLLOW`, so a link at the leaf
 *     is refused, and the descriptor pins the directory's identity;
 *   * after the names are read and typed, the chain is walked again and the
 *     name's `(dev, ino)` must still equal the descriptor's, else `ERACE`.
 *
 * Kinds come from the directory entries themselves (`withFileTypes`), so a
 * link is `link` and is never followed, an entry needs no per-name `lstat`
 * (a readable directory without search permission lists as it does on py),
 * and an entry removed while the listing runs is still listed rather than
 * failing the call. An entry whose type the host cannot report is `other`.
 * A link's `inside` is whether `resolveWithin` admits it and the resolved
 * path holds no symlink, so a link loop answers `false` here as on py. The
 * order is UTF-8 byte order, which is code point order, the order py sorts
 * by; JS's default string order (UTF-16 units) differs outside the BMP. */
function rawListDirConfined(real: string): DirEntry[] {
  // A listing that raced a writer is taken again, a bounded number of times,
  // before answering `ERACE`: on the by-name path an unrelated sibling
  // created in a parent directory also moves the stamp.
  for (let attempt = 0; attempt < OPEN_ATTEMPTS; attempt++) {
    let fd = -1
    try {
      assertRealDirChain(real)
      fd = fs.openSync(
        real, fs.constants.O_RDONLY | DIR_OPEN_FLAG | O_NOFOLLOW | O_NONBLOCK)
    } catch (e) {
      const code = errnoCode(e)
      if (code === 'ENOENT') {
        throw new FsOpError(
          'ENOENT', 'the directory to list does not exist', sanitized(real))
      }
      if (code === 'ENOTDIR') {
        throw new FsOpError(
          'ENOTDIR', 'the path to list is not a directory', sanitized(real))
      }
      if (code === 'ELOOP') {
        throw new ConfinementError(
          'EOUTSIDE',
          'the directory to list is a symlink, so the listing would leave the '
          + 'session workspace root',
          sanitized(real))
      }
      throw e
    }
    try {
      const st = fs.fstatSync(fd)
      if (!st.isDirectory()) {
        throw new FsOpError(
          'ENOTDIR', 'the path to list is not a directory', sanitized(real))
      }
      let readFrom = real
      if (listDirThroughFd()) {
        const viaFd = `${PROC_FD_DIR}/${fd}`
        const held = fs.statSync(viaFd, { bigint: true })
        if (`${held.dev}:${held.ino}` === fdIdentity(fd)) readFrom = viaFd
      }
      const byName = readFrom === real
      const before = byName ? parentChainStamp(real) : ''
      const dirents = fs.readdirSync(readFrom, { withFileTypes: true })
      const found = dirents.map((d) => {
        let kind = 'other'
        if (d.isSymbolicLink()) kind = 'link'
        else if (d.isDirectory()) kind = 'dir'
        else if (d.isFile()) kind = 'file'
        return { name: String(d.name), kind }
      })
      found.sort((a, b) =>
        Buffer.compare(Buffer.from(a.name, 'utf8'), Buffer.from(b.name, 'utf8')))
      const out = found.map(({ name, kind }) => ({
        name, kind,
        inside: kind !== 'link' || linkInside(path.join(real, name)),
      }))
      if (before === null || !dirIsFd(fd, real)
          || (byName && parentChainStamp(real) !== before)) {
        continue
      }
      return out
    } finally {
      fs.closeSync(fd)
    }
  }
  throw new FsOpError(
    'ERACE',
    'the directory to list, or a directory above it, kept changing while it '
    + 'was being read, so no listing was returned',
    sanitized(real))
}

/** Where `/proc/self/fd/N` reaches the open file itself (Linux), the listing
 * is read through the held descriptor rather than by name. */
const PROC_FD_DIR = '/proc/self/fd'

/** Does this host list through the held descriptor? True on Linux with
 * `/proc` mounted; false elsewhere (macOS's `/dev/fd/N` cannot be read as a
 * directory), where the by-name read with the identity and ctime checks is
 * used. */
export function listDirThroughFd(): boolean {
  if (process.platform !== 'linux') return false
  try {
    return fs.statSync(PROC_FD_DIR).isDirectory()
  } catch {
    return false
  }
}

/** `O_DIRECTORY` where the host has it, so the open itself refuses a
 * non-directory; the `fstat` check after the open covers a host without it. */
const DIR_OPEN_FLAG = fs.constants.O_DIRECTORY ?? 0

/** `(ino, ctime)` of every directory from the workspace root down to the
 * PARENT of `real`, or `null` when one cannot be read. Renaming a name in a
 * directory changes that directory's ctime, and ctime cannot be set back by a
 * caller, so a swap of `real` (or of any directory above it) that is made and
 * undone while the listing is read still changes this stamp. */
function parentChainStamp(real: string): string | null {
  const root = workspaceRoot()
  const rel = path.relative(root, path.dirname(real))
  if (real === root || rel.startsWith('..')) return ''
  const parts = rel === '' ? [] : rel.split(path.sep)
  const out: string[] = []
  let cur = root
  try {
    for (const part of ['', ...parts]) {
      if (part !== '') cur = path.join(cur, part)
      const st = fs.lstatSync(cur, { bigint: true })
      out.push(`${st.ino}:${st.ctimeNs}`)
    }
  } catch {
    return null
  }
  return out.join('/')
}

/** Does the directory `real` still name the inode `fd` holds? The chain is
 * walked again first, so a component swapped for a symlink answers no. */
function dirIsFd(fd: number, real: string): boolean {
  try {
    assertRealDirChain(real)
  } catch {
    return false
  }
  const named = nameIdentity(real)
  return named !== null && named === fdIdentity(fd)
}

/** Does the link `full` resolve inside the jail? Asked of the family-1 guard,
 * plus one check: the resolved path must hold no symlink component, which is
 * what a link loop leaves behind (an unresolvable path). Never opens the
 * target. Peer of py `_link_inside`. */
function linkInside(full: string): boolean {
  let resolved: string
  try {
    resolved = resolveWithin(full)
  } catch (e) {
    if (e instanceof FsOpError) return false
    throw e
  }
  const root = workspaceRoot()
  const rel = path.relative(root, resolved)
  let cur = root
  for (const part of rel === '' ? [] : rel.split(path.sep)) {
    cur = path.join(cur, part)
    try {
      if (fs.lstatSync(cur).isSymbolicLink()) return false
    } catch {
      return true      // a missing component: a dangling target, judged by place
    }
  }
  return true
}

// ---------------------------------------------------------------------------
// apply totality over the enumeration, then export the wrapped entry points
// ---------------------------------------------------------------------------
// Driven by the tables rather than by a wrapper per function, so the
// single-choke-point enumeration and the totality guarantee cannot drift apart:
// `tests/fs_confinement_families.test.ts` asserts every listed name is wrapped.
// Everything above and below calls the WRAPPED binding (module-scope `const`s
// initialised here, before any op can run), so an internal call
// (`openConfinedWrite` -> `resolveWithin`, `discardWrite` -> `removeConfined`)
// is total too.

const RAW: Record<string, (...a: never[]) => unknown> = {
  resolveWithin: rawResolveWithin as (...a: never[]) => unknown,
  garbageDir: rawGarbageDir as (...a: never[]) => unknown,
  preimageDir: rawPreimageDir as (...a: never[]) => unknown,
  freshSidecar: rawFreshSidecar as (...a: never[]) => unknown,
  resolveSidecar: rawResolveSidecar as (...a: never[]) => unknown,
  openConfinedWrite: rawOpenConfinedWrite as (...a: never[]) => unknown,
  writeThrough: rawWriteThrough as (...a: never[]) => unknown,
  snapshotPreimage: rawSnapshotPreimage as (...a: never[]) => unknown,
  confirmLanded: rawConfirmLanded as (...a: never[]) => unknown,
  replaceConfined: rawReplaceConfined as (...a: never[]) => unknown,
  installCapturedSidecar: rawInstallCapturedSidecar as (...a: never[]) => unknown,
  parkCapturedSidecar: rawParkCapturedSidecar as (...a: never[]) => unknown,
  installParkedSidecar: rawInstallParkedSidecar as (...a: never[]) => unknown,
  removeConfined: rawRemoveConfined as (...a: never[]) => unknown,
  mkdirConfined: rawMkdirConfined as (...a: never[]) => unknown,
  rmdirConfined: rawRmdirConfined as (...a: never[]) => unknown,
  closeHandle: rawCloseHandle as (...a: never[]) => unknown,
  discardWrite: rawDiscardWrite as (...a: never[]) => unknown,
  lexistsConfined: rawLexistsConfined as (...a: never[]) => unknown,
  isDirConfined: rawIsDirConfined as (...a: never[]) => unknown,
  readPinnedConfined: rawReadPinnedConfined as (...a: never[]) => unknown,
  readBytesConfined: rawReadBytesConfined as (...a: never[]) => unknown,
  readTextConfined: rawReadTextConfined as (...a: never[]) => unknown,
  listDirConfined: rawListDirConfined as (...a: never[]) => unknown,
  sameFileIdentity: rawSameFileIdentity as (...a: never[]) => unknown,
  pathRelation: rawPathRelation as (...a: never[]) => unknown,
}

const GUARD: Record<string, (...a: never[]) => unknown> = {}
for (const entries of Object.values(PATH_FAMILIES)) {
  for (const entry of entries) {
    if (RAW[entry] === undefined) {
      throw new Error(`PATH_FAMILIES names \`${entry}\`, which has no implementation`)
    }
    GUARD[entry] = makeTotal(entry, RAW[entry])
  }
}
for (const entry of READ_HELPERS) {
  if (RAW[entry] === undefined) {
    throw new Error(`READ_HELPERS names \`${entry}\`, which has no implementation`)
  }
  GUARD[entry] = makeTotal(entry, RAW[entry])
}

/** family 1, see `rawResolveWithin`. */
export const resolveWithin = GUARD.resolveWithin as typeof rawResolveWithin
/** family 2, see `rawGarbageDir`. */
export const garbageDir = GUARD.garbageDir as typeof rawGarbageDir
/** family 2, see `rawPreimageDir`. */
export const preimageDir = GUARD.preimageDir as typeof rawPreimageDir
/** family 2, see `rawFreshSidecar`. */
export const freshSidecar = GUARD.freshSidecar as typeof rawFreshSidecar
/** family 3, see `rawResolveSidecar`. */
export const resolveSidecar = GUARD.resolveSidecar as typeof rawResolveSidecar
/** family 4, see `rawOpenConfinedWrite`. */
export const openConfinedWrite =
  GUARD.openConfinedWrite as typeof rawOpenConfinedWrite
/** family 4, see `rawWriteThrough`. */
export const writeThrough = GUARD.writeThrough as typeof rawWriteThrough
/** family 4, see `rawSnapshotPreimage`. */
export const snapshotPreimage =
  GUARD.snapshotPreimage as typeof rawSnapshotPreimage
/** family 4, see `rawConfirmLanded`. */
export const confirmLanded = GUARD.confirmLanded as typeof rawConfirmLanded
/** family 4, see `rawReplaceConfined`. */
export const replaceConfined = GUARD.replaceConfined as typeof rawReplaceConfined
/** family 4, see `rawInstallCapturedSidecar`. */
export const installCapturedSidecar =
  GUARD.installCapturedSidecar as typeof rawInstallCapturedSidecar
/** family 4, see `rawParkCapturedSidecar`. */
export const parkCapturedSidecar =
  GUARD.parkCapturedSidecar as typeof rawParkCapturedSidecar
/** family 4, see `rawInstallParkedSidecar`. */
export const installParkedSidecar =
  GUARD.installParkedSidecar as typeof rawInstallParkedSidecar
/** family 4, see `rawRemoveConfined`. */
export const removeConfined = GUARD.removeConfined as typeof rawRemoveConfined
/** family 4, see `rawMkdirConfined`. */
export const mkdirConfined = GUARD.mkdirConfined as typeof rawMkdirConfined
/** family 4, see `rawRmdirConfined`. */
export const rmdirConfined = GUARD.rmdirConfined as typeof rawRmdirConfined
/** family 4, see `rawCloseHandle`. */
export const closeHandle = GUARD.closeHandle as typeof rawCloseHandle
/** family 4, see `rawDiscardWrite`. */
export const discardWrite = GUARD.discardWrite as typeof rawDiscardWrite
/** read helper, see `rawLexistsConfined`. */
export const lexistsConfined = GUARD.lexistsConfined as typeof rawLexistsConfined
/** read helper, see `rawIsDirConfined`. */
export const isDirConfined = GUARD.isDirConfined as typeof rawIsDirConfined
/** read helper, see `rawReadPinnedConfined`. */
export const readPinnedConfined =
  GUARD.readPinnedConfined as typeof rawReadPinnedConfined
/** read helper, see `rawReadBytesConfined`. */
export const readBytesConfined =
  GUARD.readBytesConfined as typeof rawReadBytesConfined
/** read helper, see `rawReadTextConfined`. */
export const readTextConfined =
  GUARD.readTextConfined as typeof rawReadTextConfined
/** read helper, see `rawListDirConfined`. */
export const listDirConfined =
  GUARD.listDirConfined as typeof rawListDirConfined
/** identity read helper, see `rawSameFileIdentity`. */
export const sameFileIdentity =
  GUARD.sameFileIdentity as typeof rawSameFileIdentity
/** identity read helper, see `rawPathRelation`. */
export const pathRelation = GUARD.pathRelation as typeof rawPathRelation

// -------------------------------------------------------- per-extern entry points
// item 410 stage 5: the entry points a `stdlib/fs.rvl` `= @ts ref` thunk imports
// at first call, one per witnessed op and one per inverse. Each mirrors its `@py`
// peer in `stdlib/fs.rvl` line for line, and reaches the filesystem ONLY through
// the guard entry points enumerated in `PATH_FAMILIES`, which
// `tests/fs_confinement_families.test.ts` scans this file to prove. The ref thunk
// calls the export positionally with the extern's parameters and returns its
// value verbatim, so a forward op returns the `{ kind, value }` Result shape the
// witnessed frame keys off, and an inverse returns `void` (Unit).

/** `write`'s preimage witness, the ts mirror of `stdlib/fs.rvl`'s WriteWitness. */
export interface WriteWitness {
  path: string
  preimage: string
  created: boolean
  /** the preimage sidecar's identity at snapshot time, which `fsRestore`
   * re-checks before installing it (issue #1016). Optional: a witness written
   * before this key existed carries none and still restores. */
  capture?: SidecarCapture | null
}
/** `rm`'s witness: the original path and where the target was parked. */
export interface RmWitness {
  path: string
  garbage: string
  /** the parked file's identity at park time, which `fsUnrm` re-checks before
   * installing it back (issue #1038). Optional: a witness written before this
   * key existed carries none and still unrms. */
  capture?: SidecarCapture | null
}
/** `move`'s witness: the resolved source and destination. */
export interface MoveWitness { from: string; to: string }
/** `mkdir`'s witness: the created directory. */
export interface MkdirWitness { path: string }

/** The `Result[Witness, FsError]` shape a forward fs op returns, the ts spelling
 * of the emitted `{ kind: 'Ok' | 'Err', value }` the witnessed runtime reads. */
export type FsResult<T> =
  | { kind: 'Ok'; value: T }
  | { kind: 'Err'; value: FsError }

/** Overwrite (or create) `p` with `contents`, snapshotting the preimage first.
 * Registers `undo fsRestore(result)` on Ok (the accumulator's binding). */
export function fsWrite(p: string, contents: string): FsResult<WriteWitness> {
  let handle: WriteHandle
  try {
    const target = resolveWithin(p)      // must #1: realpath BEFORE the check
    // ...and then the syscall-time guard, which is what actually opens the
    // file: it chain-checks every directory component, opens the leaf
    // O_NOFOLLOW, and re-establishes the fd's identity against the name. A
    // non-regular target is ENOTFILE, a missing parent ENOENT (we create no
    // directories, so the inverse leaves zero residue), and a HARDLINKED target
    // is EMULTILINK, realpath cannot see through a hard link, so a
    // multiply-linked name is refused rather than written through. The open
    // does not truncate: a refusal leaves the target byte-identical, and
    // Ok-conditional registration means no inverse.
    handle = openConfinedWrite(target)
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
  try {
    let preimage = ''
    if (!handle.created) {
      // snapshot the preimage INSIDE the root (must #3) before diverging it,
      // taken from the verified fd, into a guarded sidecar path. A refused
      // sidecar (a planted `.revl-fs-preimage` symlink) fails HERE, before any
      // byte is written, so the target is untouched.
      preimage = snapshotPreimage(handle)
    }
    writeThrough(handle, contents)
    // the bytes reached the inode the check admitted, but a competing writer
    // that unlinked the leaf mid-call left that inode an ORPHAN, and Ok would
    // then claim a mutation at a path which does not hold it. Confinement was
    // never in question here; the RESULT was. A parted name is an Err, so no
    // witness, no inverse, and discardWrite clears the preimage sidecar.
    confirmLanded(handle)
    return {
      kind: 'Ok',
      value: {
        path: handle.real,
        preimage,
        created: handle.created,
        capture: handle.capture,
      },
    }
  } catch (e) {
    discardWrite(handle)   // residue-free: an Err registers no inverse
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  } finally {
    closeHandle(handle)
  }
}

/** Remove `p` by parking it in the session garbage dir (inside the root).
 * Registers `undo fsUnrm(result)` on Ok. */
export function fsRm(p: string): FsResult<RmWitness> {
  try {
    const target = resolveWithin(p)      // must #1
    if (!lexistsConfined(target)) {
      // Ok-conditional: an rm on a missing path registers nothing (item 243).
      return { kind: 'Err', value: { code: 'ENOENT', message: 'no such file', path: target } }
    }
    // must #3: inside root, and the garbage dir is now itself resolved and
    // refused if it is a symlink, so a planted `.revl-fs-garbage` link can no
    // longer park the removed file outside the boundary.
    const parked = freshSidecar(garbageDir(), 'rm')
    // the park IS the capture: `fsRm`'s sidecar is the removed file itself,
    // moved by a rename, so its identity is recorded from the slot the rename
    // just filled (issue #1038) and `fsUnrm` can prove the file it installs
    // back is the file that was parked. A SUPERSET key, like `fsWrite`'s; when
    // the parked file opens read-only the capture also carries its sha256
    // (issue #2666), which no same-tick rewrite can hide.
    const capture = parkCapturedSidecar(target, parked)
    return { kind: 'Ok', value: { path: target, garbage: parked, capture } }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** Rename `src` -> `dst` (both confined). Registers `undo fsUnmove(result)`. */
export function fsMove(src: string, dst: string): FsResult<MoveWitness> {
  try {
    const realFrom = resolveWithin(src)  // must #1, BOTH endpoints
    const realTo = resolveWithin(dst)
    if (!lexistsConfined(realFrom)) {
      return { kind: 'Err', value: { code: 'ENOENT', message: 'no such source', path: realFrom } }
    }
    if (lexistsConfined(realTo)) {
      return { kind: 'Err', value: { code: 'EEXIST', message: 'destination exists', path: realTo } }
    }
    replaceConfined(realFrom, realTo)
    return { kind: 'Ok', value: { from: realFrom, to: realTo } }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** Create directory `p`. Registers `undo fsRmdirIfEmpty(result)` on Ok. */
export function fsMkdir(p: string): FsResult<MkdirWitness> {
  try {
    const target = resolveWithin(p)      // must #1
    if (lexistsConfined(target)) {
      return { kind: 'Err', value: { code: 'EEXIST', message: 'path already exists', path: target } }
    }
    mkdirConfined(target)
    return { kind: 'Ok', value: { path: target } }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The terminal inverse every restore names as its `undo`. A completed
 * host-local reversal has acquired nothing to release, so tearing it down is a
 * no-op. It touches no filesystem, so it needs no confinement. This is what
 * lets the restores below be `acquire` (which mandates an `undo`) without
 * inventing a spurious re-mutation. */
export function fsSettled(): void {
  return
}

/** Inverse of `fsWrite`: restore the preimage snapshot over the target, or
 * delete the created file. Confined (must #2), idempotent on replay. */
export function fsRestore(w: WriteWitness): void {
  // must #2: BOTH endpoints are confined, not just the target. The target is a
  // `named-endpoint`; the preimage is the SOURCE of a rename, and a rename
  // REMOVES what it names, so an unguarded source made this capability-free
  // inverse a steal-and-destroy primitive for any file the process can reach
  // (item 422 F1). It routes through the `inverse-source` guard, which confines
  // it AND requires it to be a sidecar this workspace itself produced. A throw
  // here is recorded by the teardown loop as restore-residue, never a silent
  // write (or a silent theft) outside the root.
  const target = resolveWithin(w.path)
  if (w.created) {
    // the file did not exist before the write: undo == delete it.
    // idempotent, a second replay finds it already gone.
    removeConfined(target)
    return
  }
  // restore the preimage snapshot over the target. the rename is atomic and
  // consumes the snapshot (residue-free). idempotent, once the snapshot is
  // gone (already restored), a second replay is a no-op.
  //
  // `resolveSidecar` proves the SLOT is one this workspace owns; it cannot
  // prove the FILE in it is still the snapshot `fsWrite` took. So the install
  // re-checks the sidecar against the identity captured at snapshot time, and
  // re-checks the installed result afterwards (issue #1016). A drifted sidecar
  // throws, which the teardown loop records as restore-residue; it is never
  // silently installed over the target. An honest restore is quiet.
  const preimage = resolveSidecar(w.preimage, 'preimage')
  if (lexistsConfined(preimage)) {
    installCapturedSidecar(preimage, target, w.capture)
  }
}

/** Inverse of `fsRm`: rename the parked file back. Confined, idempotent. */
export function fsUnrm(w: RmWitness): void {
  const target = resolveWithin(w.path)   // must #2, the TARGET endpoint
  // ...and the SOURCE endpoint, the same rename-steals-what-it-names hole
  // `fsRestore` had: only a sidecar from the session garbage dir is admissible.
  const parked = resolveSidecar(w.garbage, 'garbage')
  // rename the parked file back. idempotent, once moved back (garbage gone),
  // a second replay is a no-op.
  //
  // `resolveSidecar` proves the SLOT is one this workspace owns; it cannot
  // prove the FILE in it is still the file `fsRm` parked there. So the install
  // re-checks the sidecar against the identity captured at park time, including
  // the content digest when the capture carries one (issue #2666), and
  // re-checks the installed result afterwards, exactly as `fsRestore` does for
  // its preimage sidecar (issue #1038). A drifted sidecar throws, which the
  // teardown loop records as restore-residue; it is never silently installed
  // over the target. An honest unrm is quiet.
  if (lexistsConfined(parked)) {
    installParkedSidecar(parked, target, w.capture)
  }
}

/** Inverse of `fsMove`: move it back. Both endpoints confined, idempotent. */
export function fsUnmove(w: MoveWitness): void {
  const src = resolveWithin(w.from)      // must #2: BOTH endpoints confined
  const dst = resolveWithin(w.to)
  // move it back. idempotent, once back (dst gone), a second replay no-ops.
  if (lexistsConfined(dst)) replaceConfined(dst, src)
}

/** Inverse of `fsMkdir`: remove the created directory iff still empty. Total. */
export function fsRmdirIfEmpty(w: MkdirWitness): void {
  const target = resolveWithin(w.path)   // must #2
  // remove the created directory iff still empty, never delete a dir the
  // activation (or a concurrent writer) populated. idempotent + total: a
  // missing or non-empty dir is left as-is, no throw.
  rmdirConfined(target)
}

// ------------------------------------------------- the observation entry points
// The OTHER half of this module, and the one a consumer's own host body needs.
//
// The four mutations above are witnessed and revertible; these three only LOOK.
// They exist because "may I touch this path, and what is there?" had no
// supported door for a USER-origin `@ts` body: 396(B) jails a user ref to the
// user compile tree, item 410's `__REVL_STDLIB_REF_ROOT__` is stdlib-origin
// only, and item 422 F1 removed the unconfined primitives the deprecated
// `globalThis.__revlFs` seam published. What was left was a guessed relative
// specifier into the install tree, which breaks whenever revl moves.
//
// So the door is a revl one: `stdlib/fs.rvl` exposes `resolve_within`, `lexists`
// and `is_dir` as ordinary `pure` externs a consumer `use`s, and these are their
// ts bodies. A consumer's own body never imports this module — it receives an
// already-CONFINED absolute path from `resolve_within` and reads it with plain
// `node:fs`, exactly as its `@py` peer would with `os`.
//
// OBSERVATION ONLY, and that is the point rather than an omission. The write
// primitives an earlier seam exported are item 422 F1 itself; they stay gone. A
// consumer that appears to need one needs a witnessed op from the catalog above,
// or a finding filed — never a new primitive here.

/** Realpath `p` and refuse it unless it lands inside the session workspace root,
 * handing the resolved absolute path back as `Ok`. The whole confinement
 * decision, and nothing else: the SAME family-1 guard every mutation routes
 * through, so a path this refuses is a path no op on this surface would touch,
 * and a path it admits is symlink-canonical and inside the root.
 *
 * `Err` carries the guard's own refusal verbatim — `EWORKSPACE` (no root
 * configured), `EOUTSIDE` (the boundary refusal), `EINVAL` (a name no filesystem
 * can hold) — so a caller distinguishes an operator mistake from a security
 * refusal without a second vocabulary. */
export function fsResolveWithin(p: string): FsResult<string> {
  try {
    return { kind: 'Ok', value: resolveWithin(p) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** Does `p` name something, once confined? `Ok(true)`/`Ok(false)` for a path
 * inside the root, `Err` with the same code `fsResolveWithin` gives for one that
 * is not — a path outside the boundary answers with a refusal, never with a
 * fact about what is out there. */
export function fsLexists(p: string): FsResult<boolean> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: lexistsConfined(target) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** Is `p` a directory, once confined? Same shape and same refusals as
 * `fsLexists`. */
export function fsIsDir(p: string): FsResult<boolean> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: isDirConfined(target) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The text of the file `p` names, once confined, and only when its bytes hash
 * to `expectedSha256`. The ts body of `stdlib/asset.rvl`'s private
 * `load_pinned`, peer of its `@py` body (item 459 F6).
 *
 * The same family-1 guard decides the path that decides every mutation's path,
 * so this reads nothing `fsResolveWithin` would refuse; the digest is then a
 * second, independent condition on top of it. `Err` carries the guard's own
 * `FsError` verbatim, so `EWORKSPACE` / `EOUTSIDE` / `ENOENT` / `ENOTFILE` /
 * `EDIGEST` / `EENCODING` / `EINVAL` are one vocabulary rather than two. */
export function fsReadPinned(p: string, expectedSha256: string): FsResult<string> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: readPinnedConfined(target, expectedSha256) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The raw bytes of the file `p` names, once confined. The ts body of
 * `stdlib/fs.rvl`'s `read_bytes` (issue #3456).
 *
 * The same family-1 guard decides the path that decides every op's path, so
 * this reads nothing `fsResolveWithin` would refuse. `Err` carries the
 * guard's own `FsError` verbatim, so `EWORKSPACE` / `EOUTSIDE` / `ENOENT`
 * (missing) / `EACCES` (not readable) / `ENOTFILE` are one vocabulary rather
 * than two. */
export function fsReadBytes(p: string): FsResult<Uint8Array> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: readBytesConfined(target) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The file `p` names as strict UTF-8 text, once confined. The ts body of
 * `stdlib/fs.rvl`'s `read_text` (issue #3456). Same guard and same refusal
 * vocabulary as `fsReadBytes`, plus `EENCODING` when one byte is not valid
 * UTF-8 — distinct from `ENOENT` (missing) and from `Ok("")` (empty file). */
export function fsReadText(p: string): FsResult<string> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: readTextConfined(target) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The entries of the directory `p` names, once confined. The ts body of
 * `stdlib/fs.rvl`'s `list_dir` (issue #3979). Same guard and same refusal
 * vocabulary as `fsReadBytes`, with `ENOTDIR` for a path that is not a
 * directory. */
export function fsListDir(p: string): FsResult<DirEntry[]> {
  try {
    const target = resolveWithin(p)
    return { kind: 'Ok', value: listDirConfined(target) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The ts spelling of `stdlib/fs.rvl`'s `PathRelation` variant: the emitted
 * runtime carries a variant as `{ kind: CaseName, value? }`. */
export type PathRelation =
  | { kind: 'Same' } | { kind: 'Contains' } | { kind: 'Within' } | { kind: 'Disjoint' }

/** Do `a` and `b` name the same file on disk, whatever the spelling? The ts body
 * of `stdlib/fs.rvl`'s `same_file`.
 *
 * Deliberately NOT confined to the workspace root: the operator-grant check it
 * serves compares a candidate directory against the application's own state
 * directory, the user's home and the filesystem root, all outside any session
 * jail. It observes identity only (the leaf `dev:ino` of each strict-realpath'd
 * ancestry), never content, and refuses a dangling link, a missing path or an
 * unresolvable name with a named `FsError` naming the caller's own spelling —
 * never with a guessed `false`. Peer of py `same_file_identity`. */
export function fsSameFile(a: string, b: string): FsResult<boolean> {
  try {
    return { kind: 'Ok', value: sameFileIdentity(a, b) }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** How `a` and `b` relate on disk: `Same`, `Contains` (`a` is an ancestor
 * directory of `b`), `Within` or `Disjoint`. The ts body of `stdlib/fs.rvl`'s
 * `relation`. Same unconfined, identity-only shape as `fsSameFile`: `Disjoint`
 * is answered only when both ancestries were fully walked, any failure is a
 * named `FsError` instead. Peer of py `path_relation`. */
export function fsRelation(a: string, b: string): FsResult<PathRelation> {
  try {
    const rel = pathRelation(a, b)
    const value: PathRelation =
      rel === 'same' ? { kind: 'Same' }
      : rel === 'contains' ? { kind: 'Contains' }
      : rel === 'within' ? { kind: 'Within' }
      : { kind: 'Disjoint' }
    return { kind: 'Ok', value }
  } catch (e) {
    if (e instanceof FsOpError) return { kind: 'Err', value: e.asError() }
    throw e
  }
}

/** The helper surface the DEPRECATED `globalThis.__revlFs` seam publishes.
 *
 * It carries the GUARD entry points and nothing else. The previous shape
 * exported the raw primitives (`replace`, `remove`, `writeFile`, `mkdirOne`,
 * `rmdir`, `snapshot`) unconfined, which is item 422 F1 itself: an exported
 * `replace` is a steal-and-destroy primitive for the whole filesystem. They are
 * removed rather than deprecated. */
export interface RevlFsHost {
  WORKSPACE_ENV: string
  GARBAGE_DIRNAME: string
  PREIMAGE_DIRNAME: string
  FsOpError: typeof FsOpError
  ConfinementError: typeof ConfinementError
  PATH_FAMILIES: typeof PATH_FAMILIES
  READ_HELPERS: typeof READ_HELPERS
  workspaceRoot: typeof workspaceRoot
  resolveWithin: typeof resolveWithin
  resolveSidecar: typeof resolveSidecar
  garbageDir: typeof garbageDir
  preimageDir: typeof preimageDir
  freshSidecar: typeof freshSidecar
  openConfinedWrite: typeof openConfinedWrite
  writeThrough: typeof writeThrough
  snapshotPreimage: typeof snapshotPreimage
  confirmLanded: typeof confirmLanded
  discardWrite: typeof discardWrite
  closeHandle: typeof closeHandle
  replaceConfined: typeof replaceConfined
  installCapturedSidecar: typeof installCapturedSidecar
  parkCapturedSidecar: typeof parkCapturedSidecar
  installParkedSidecar: typeof installParkedSidecar
  removeConfined: typeof removeConfined
  mkdirConfined: typeof mkdirConfined
  rmdirConfined: typeof rmdirConfined
  lexistsConfined: typeof lexistsConfined
}

const HOST: RevlFsHost = {
  WORKSPACE_ENV,
  GARBAGE_DIRNAME,
  PREIMAGE_DIRNAME,
  FsOpError,
  ConfinementError,
  PATH_FAMILIES,
  READ_HELPERS,
  workspaceRoot,
  resolveWithin,
  resolveSidecar,
  garbageDir,
  preimageDir,
  freshSidecar,
  openConfinedWrite,
  writeThrough,
  snapshotPreimage,
  confirmLanded,
  discardWrite,
  closeHandle,
  replaceConfined,
  installCapturedSidecar,
  parkCapturedSidecar,
  installParkedSidecar,
  removeConfined,
  mkdirConfined,
  rmdirConfined,
  lexistsConfined,
}

// DEPRECATED (item 410 stage 5): install on import for out-of-tree embedders
// (and the harness `fs_host_install`) that still pre-import this module for the
// `globalThis.__revlFs` seam. `stdlib/fs.rvl` no longer reaches through it, it
// imports the per-extern entry points above via `= @ts ref`. Retained for one
// deprecation release, then removed with a note.
;(globalThis as unknown as { __revlFs?: RevlFsHost }).__revlFs = HOST

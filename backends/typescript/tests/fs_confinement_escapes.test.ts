// Every executed escape from roadmap item 422's filesystem-confinement audit,
// carried as a ts-tier regression (the peer of tests/test_fs_confinement_escapes.py).
//
// F1-F4 were fixed on the PY tier in `037d14aa` and the item header was written
// as though that closed them everywhere. It did not: `revl_fs_ts.ts` carried
// every one of them untouched, and F1's reproducer was public. Each test below
// was RUN against the pre-fix module first and reproduced the escape it names,
// the outside file destroyed, the workspace bytes written outside the root, the
// hardlink written through, the concurrent writer diverting a write out of the
// jail, so none of them is a hypothetical.
//
// These drive the host module's entry points DIRECTLY rather than a compiled
// artifact. That is deliberate: an inverse carries no capability token, and
// `revl recover` reconstructs one from a WAL witness with no revl source
// involved, so the witness a test hands `fsRestore`/`fsUnrm` is exactly the
// attacker's reach. `ts_witnessed_fs.test.ts` covers the composed path.
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { Worker } from 'node:worker_threads'
import { fileURLToPath } from 'node:url'
import * as host from '../revl_fs_ts.ts'
import {
  FsOpError, PATH_FAMILIES, READ_HELPERS, SIDECAR_KINDS,
  fsMkdir, fsMove, fsRestore, fsRm, fsUnrm, fsWrite,
  freshSidecar, garbageDir, preimageDir, resolveSidecar, resolveWithin,
} from '../revl_fs_ts.ts'

const CANARY = 'CANARY - outside the workspace\n'
// Written as escapes rather than a literal byte so this file stays text.
const NUL_PATH = 'a\u0000b.txt'
const NUL_DIR = 'a\u0000b'

let base: string
let ws: string
let outside: string
let saved: string | undefined

beforeEach(() => {
  base = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-fs-')))
  ws = path.join(base, 'ws')
  outside = path.join(base, 'outside')
  fs.mkdirSync(ws)
  fs.mkdirSync(outside)
  fs.writeFileSync(path.join(outside, 'canary.txt'), CANARY)
  saved = process.env.REVL_FS_WORKSPACE
  process.env.REVL_FS_WORKSPACE = ws
})

afterEach(() => {
  if (saved === undefined) delete process.env.REVL_FS_WORKSPACE
  else process.env.REVL_FS_WORKSPACE = saved
  fs.rmSync(base, { recursive: true, force: true })
})

/** Stop a swapper worker and WAIT until its thread has exited (issue #1539).
 *
 * `worker.terminate()` only requests the stop and returns a promise. Left
 * unawaited, the swapper can still be looping when `afterEach` removes the
 * workspace: it recreates its target between `rmSync` emptying `ws` and
 * removing it, and the cleanup fails with `ENOTEMPTY ... rmdir '<base>/ws'`
 * (seen once on a loaded CI runner). The guard under test is synchronous, so
 * the swapper is the only writer that can still be running at that point; the
 * failure was the test racing its own writer, not a confinement defect. A
 * thread that has exited reports `threadId` -1, which the tests assert before
 * they return. */
async function stopSwapper(worker: Worker): Promise<void> {
  await worker.terminate()
  expect(worker.threadId, 'the swapper must have exited before cleanup').toBe(-1)
}

function inWs(rel: string): string { return path.join(ws, rel) }
function outWs(rel: string): string { return path.join(outside, rel) }
function exists(p: string): boolean {
  try { fs.lstatSync(p); return true } catch { return false }
}

// ===========================================================================
// F1 (CRITICAL), an inverse's SOURCE endpoint was never confined
// ===========================================================================

describe('F1: an inverse cannot name a source outside the workspace root', () => {
  it('fsRestore cannot steal a file from outside the root', () => {
    // `replace` is a RENAME: an unconfined source is not merely readable, it is
    // REMOVED from where it lives. Pre-fix this both stole the bytes into the
    // workspace and destroyed the file at its original location.
    const victim = outWs('canary.txt')
    fs.writeFileSync(inWs('inside.txt'), 'inside\n')

    expect(() => fsRestore({ path: 'inside.txt', preimage: victim, created: false }))
      .toThrow(FsOpError)

    expect(fs.readFileSync(victim, 'utf-8')).toBe(CANARY)
    expect(fs.readFileSync(inWs('inside.txt'), 'utf-8')).toBe('inside\n')
  })

  it('fsUnrm cannot steal a file from outside the root', () => {
    const victim = outWs('canary.txt')
    fs.writeFileSync(inWs('inside.txt'), 'inside\n')

    expect(() => fsUnrm({ path: 'inside.txt', garbage: victim }))
      .toThrow(FsOpError)

    expect(fs.readFileSync(victim, 'utf-8')).toBe(CANARY)
    expect(fs.readFileSync(inWs('inside.txt'), 'utf-8')).toBe('inside\n')
  })

  it('an inverse source must be a sidecar this workspace produced', () => {
    // Confinement alone is not enough. A source anywhere INSIDE the root would
    // still make a capability-free `pure` inverse an arbitrary
    // move-anything-in-the-workspace primitive, so the source is restricted to
    // the two directories the reversal machinery owns.
    fs.writeFileSync(inWs('victim.txt'), 'a workspace file, not a sidecar\n')
    fs.writeFileSync(inWs('target.txt'), 'target\n')

    expect(() => fsRestore(
      { path: 'target.txt', preimage: inWs('victim.txt'), created: false }))
      .toThrow(/session preimage directory/)
    expect(() => fsUnrm({ path: 'target.txt', garbage: inWs('victim.txt') }))
      .toThrow(/session garbage directory/)

    expect(fs.readFileSync(inWs('victim.txt'), 'utf-8'))
      .toBe('a workspace file, not a sidecar\n')
    expect(fs.readFileSync(inWs('target.txt'), 'utf-8')).toBe('target\n')
  })

  it('a garbage sidecar is not admissible as a preimage (kinds do not cross)', () => {
    const parked = freshSidecar(garbageDir(), 'rm')
    fs.writeFileSync(parked, 'parked\n')
    fs.writeFileSync(inWs('target.txt'), 'target\n')
    expect(() => fsRestore({ path: 'target.txt', preimage: parked, created: false }))
      .toThrow(/session preimage directory/)
  })

  it('the round trip a real witness takes still works', () => {
    // The guard shrank the primitive; it must not have broken it. A witness
    // this workspace actually produced still restores.
    fs.writeFileSync(inWs('doc.txt'), 'v1\n')
    const r = fsWrite('doc.txt', 'v2\n')
    expect(r.kind).toBe('Ok')
    expect(fs.readFileSync(inWs('doc.txt'), 'utf-8')).toBe('v2\n')
    if (r.kind !== 'Ok') return
    fsRestore(r.value)
    expect(fs.readFileSync(inWs('doc.txt'), 'utf-8')).toBe('v1\n')
    // residue-free: the snapshot was consumed by the rename
    expect(fs.readdirSync(inWs('.revl-fs-preimage'))).toEqual([])
    // and a replay is a no-op, not a throw (item 243 rule 5)
    fsRestore(r.value)
    expect(fs.readFileSync(inWs('doc.txt'), 'utf-8')).toBe('v1\n')
  })

  it('an rm round trip still works and unrm is idempotent', () => {
    fs.writeFileSync(inWs('gone.txt'), 'bytes\n')
    const r = fsRm('gone.txt')
    expect(r.kind).toBe('Ok')
    expect(exists(inWs('gone.txt'))).toBe(false)
    if (r.kind !== 'Ok') return
    fsUnrm(r.value)
    expect(fs.readFileSync(inWs('gone.txt'), 'utf-8')).toBe('bytes\n')
    fsUnrm(r.value)
    expect(fs.readFileSync(inWs('gone.txt'), 'utf-8')).toBe('bytes\n')
    expect(fs.readdirSync(inWs('.revl-fs-garbage'))).toEqual([])
  })
})

// ===========================================================================
// F2 (HIGH), the sidecar directories themselves
// ===========================================================================

describe('F2: a planted sidecar symlink cannot redirect the reversal machinery', () => {
  it('a .revl-fs-preimage symlink cannot exfiltrate a workspace file', () => {
    // `mkdirSync(d, { recursive: true })` SUCCEEDS on a pre-existing symlink,
    // and the old callers returned the unresolved join, so the preimage
    // snapshot of a workspace file landed outside the root.
    fs.symlinkSync(outside, inWs('.revl-fs-preimage'))
    fs.writeFileSync(inWs('confidential.txt'), 'WORKSPACE SECRET\n')

    const r = fsWrite('confidential.txt', 'overwritten\n')
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EOUTSIDE')
    expect(r.value.message).toMatch(/sidecar directory is a symlink/)

    // refused BEFORE any byte was written: the target is byte-identical
    expect(fs.readFileSync(inWs('confidential.txt'), 'utf-8'))
      .toBe('WORKSPACE SECRET\n')
    expect(fs.readdirSync(outside)).toEqual(['canary.txt'])
  })

  it('a .revl-fs-garbage symlink cannot park a removed file outside the root', () => {
    fs.symlinkSync(outside, inWs('.revl-fs-garbage'))
    fs.writeFileSync(inWs('parked.txt'), 'PARKED SECRET\n')

    const r = fsRm('parked.txt')
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EOUTSIDE')

    // Ok-conditional registration: a refused rm removed nothing
    expect(fs.readFileSync(inWs('parked.txt'), 'utf-8')).toBe('PARKED SECRET\n')
    expect(fs.readdirSync(outside)).toEqual(['canary.txt'])
  })

  it('a dangling sidecar symlink is refused by type, not normalized away', () => {
    // realpath happily normalizes a dangling link; only an lstat sees it.
    fs.symlinkSync(path.join(base, 'nowhere'), inWs('.revl-fs-garbage'))
    fs.writeFileSync(inWs('parked.txt'), 'x\n')
    const r = fsRm('parked.txt')
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EOUTSIDE')
  })

  it.each(['.revl-fs-garbage', '.revl-fs-preimage'])(
    'the refusal for a symlinked %s names the in-root path only (#3394)', (name) => {
      // outside/hop -> far-outside, and the sidecar name -> outside/hop: the
      // resolved target must not reach the program through the error's path.
      const far = path.join(base, 'far-outside')
      fs.mkdirSync(far)
      const hop = outWs('hop')
      fs.symlinkSync(far, hop)
      fs.symlinkSync(hop, inWs(name))

      let caught: unknown
      try { (name === '.revl-fs-garbage' ? garbageDir : preimageDir)() } catch (e) { caught = e }
      expect(caught).toBeInstanceOf(FsOpError)
      const err = caught as FsOpError
      expect(err.code).toBe('EOUTSIDE')
      expect(err.path).toBe(path.join(ws, name))
      for (const leak of [outside, far]) expect(err.path).not.toContain(leak)

      // the same record reaches the program through a forward op
      fs.writeFileSync(inWs('payload.txt'), 'x')
      const r = name === '.revl-fs-preimage' ? fsWrite('payload.txt', 'y') : fsRm('payload.txt')
      expect(r.kind).toBe('Err')
      if (r.kind !== 'Err') return
      expect(r.value.path).toBe(path.join(ws, name))
    })

  it('a sidecar may only be created in a sidecar directory', () => {
    fs.mkdirSync(inWs('sub'))
    expect(() => freshSidecar(inWs('sub'), 'rm')).toThrow(/garbage or preimage/)
    expect(() => freshSidecar(outside, 'rm')).toThrow(FsOpError)
  })

  it('resolveSidecar refuses a source that is not in the matching directory', () => {
    const parked = freshSidecar(garbageDir(), 'rm')
    expect(resolveSidecar(parked, 'garbage')).toBe(parked)
    expect(() => resolveSidecar(parked, 'preimage')).toThrow(FsOpError)
    expect(() => resolveSidecar(garbageDir(), 'garbage')).toThrow(FsOpError)
  })

  it('the sidecar directories are still created inside the root (must #3)', () => {
    expect(garbageDir()).toBe(inWs(SIDECAR_KINDS.garbage))
    expect(preimageDir()).toBe(inWs(SIDECAR_KINDS.preimage))
    expect(fs.lstatSync(garbageDir()).isDirectory()).toBe(true)
  })
})

// ===========================================================================
// F3 (HIGH), hardlink aliases, which realpath cannot see at all
// ===========================================================================

describe('F3: a hardlinked target is refused, not written through', () => {
  it('write refuses a hardlink alias out of the root', () => {
    const canary = outWs('canary.txt')
    const alias = inWs('alias.txt')
    fs.linkSync(canary, alias)            // one inode, two names

    const r = fsWrite('alias.txt', 'PWNED THROUGH THE HARDLINK\n')
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EMULTILINK')

    // Ok-conditional registration: nothing registered, and both names still
    // hold the original bytes on the still-shared inode.
    expect(fs.readFileSync(canary, 'utf-8')).toBe(CANARY)
    expect(fs.readFileSync(alias, 'utf-8')).toBe(CANARY)
    expect(fs.statSync(canary).ino).toBe(fs.statSync(alias).ino)
  })

  it('a hardlink INSIDE the root is refused too, and says why', () => {
    // The cost is real and stated plainly: the guard cannot tell an inside
    // alias from an outside one through the inode, so it refuses both.
    fs.writeFileSync(inWs('a.txt'), 'shared\n')
    fs.linkSync(inWs('a.txt'), inWs('b.txt'))
    const r = fsWrite('a.txt', 'x\n')
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EMULTILINK')
    expect(r.value.message).toMatch(/more than one hard link/)
  })

  it('the refused write leaves no preimage residue', () => {
    fs.linkSync(outWs('canary.txt'), inWs('alias.txt'))
    fsWrite('alias.txt', 'x\n')
    if (exists(inWs('.revl-fs-preimage'))) {
      expect(fs.readdirSync(inWs('.revl-fs-preimage'))).toEqual([])
    }
  })
})

// ===========================================================================
// F4 (MEDIUM), the check-to-syscall window
// ===========================================================================

describe('F4: a concurrent writer cannot divert a write out of the root', () => {
  it('survives a leaf swapped for an outside symlink under the write', async () => {
    // Pre-fix, `resolveWithin` was followed by a NAME-BASED `writeFileSync`,
    // and a competing writer in the workspace swapping the leaf for a symlink
    // in that window diverted the write outside the root, reproduced in 88
    // attempts. Post-fix the leaf is opened O_NOFOLLOW, the directory chain is
    // lstat-checked, the fd's (dev, ino) is re-established against the name,
    // and every byte goes through the fd.
    const target = inWs('racy.txt')
    const victim = outWs('raced.txt')
    fs.writeFileSync(target, 'v1')

    const deadline = Date.now() + 4000
    const worker = new Worker(
      new URL('./fs_confinement_swapper.ts', import.meta.url),
      { workerData: { target, victim, deadline } },
    )
    try {
      while (Date.now() < deadline) {
        // No try/catch on purpose: the guard's entry points are total, so a
        // raw throw escaping here is a real regression, not a transient.
        const r = fsWrite('racy.txt', 'RACED PAYLOAD')
        expect(['Ok', 'Err']).toContain(r.kind)
        if (exists(victim)) break
      }
    } finally {
      await stopSwapper(worker)
    }

    expect(exists(victim)).toBe(false)
    expect(fs.readdirSync(outside)).toEqual(['canary.txt'])
  }, 30_000)

  it('a write racing an unlink refuses rather than claiming Ok', async () => {
    // The fd keeps the bytes on the inode the check admitted, but the NAME may
    // no longer hold them. Reporting Ok would enumerate a write nobody can see
    // and register an undo over a change that never became visible.
    const target = inWs('vanishing.txt')
    fs.writeFileSync(target, 'v1')
    const deadline = Date.now() + 4000
    const worker = new Worker(
      new URL('./fs_confinement_swapper.ts', import.meta.url),
      { workerData: { target, victim: outWs('unused.txt'), deadline,
        unlinkOnly: true } },
    )
    let sawRace = false
    try {
      while (Date.now() < deadline) {
        const r = fsWrite('vanishing.txt', 'payload')
        if (r.kind === 'Err' && r.value.code === 'ERACE') { sawRace = true; break }
      }
    } finally {
      await stopSwapper(worker)
    }
    // Not asserted as guaranteed to happen (it is a race), but when it does the
    // answer must be ERACE and never a false Ok.
    if (sawRace) expect(exists(outWs('unused.txt'))).toBe(false)
  }, 30_000)

  it('an unraced write still returns Ok and is reversible', () => {
    fs.writeFileSync(inWs('plain.txt'), 'v1\n')
    const r = fsWrite('plain.txt', 'v2\n')
    expect(r.kind).toBe('Ok')
    if (r.kind !== 'Ok') return
    expect(fs.readFileSync(inWs('plain.txt'), 'utf-8')).toBe('v2\n')
    fsRestore(r.value)
    expect(fs.readFileSync(inWs('plain.txt'), 'utf-8')).toBe('v1\n')
  })
})

// ===========================================================================
// The guard surface itself
// ===========================================================================

describe('the guard entry points are confined and total', () => {
  it('refuses a path outside the root, symlinked or spelled with ..', () => {
    fs.symlinkSync(outside, inWs('escape'))
    expect(() => resolveWithin('escape/canary.txt')).toThrow(/escapes the session/)
    expect(() => resolveWithin('../outside/canary.txt')).toThrow(/escapes the session/)
    expect(() => resolveWithin(outWs('canary.txt'))).toThrow(/escapes the session/)
  })

  it('does not mistake a sibling sharing the root as a name prefix', () => {
    const sibling = `${ws}-evil`
    fs.mkdirSync(sibling)
    fs.writeFileSync(path.join(sibling, 'x.txt'), 'x')
    expect(() => resolveWithin(path.join(sibling, 'x.txt')))
      .toThrow(/escapes the session/)
  })

  it('refuses every op when no workspace root is configured', () => {
    delete process.env.REVL_FS_WORKSPACE
    for (const r of [fsWrite('a.txt', 'x'), fsRm('a.txt'),
      fsMove('a.txt', 'b.txt'), fsMkdir('d')]) {
      expect(r.kind).toBe('Err')
      if (r.kind === 'Err') expect(r.value.code).toBe('EWORKSPACE')
    }
  })

  it('refuses the workspace root itself as a target', () => {
    const r = fsRm(ws)
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EWORKSPACE')
  })

  it('a NUL byte in a path is refused, not thrown as a raw TypeError', () => {
    // node rejects a NUL with a TypeError (ERR_INVALID_ARG_VALUE), which is
    // not an errno error and escaped every entry point's catch, breaking
    // fs.rvl's declared `-> Result[_, FsError]` contract.
    for (const r of [fsWrite(NUL_PATH, 'x'), fsRm(NUL_PATH),
      fsMove(NUL_PATH, 'c.txt'), fsMkdir(NUL_DIR)]) {
      expect(r.kind).toBe('Err')
      if (r.kind !== 'Err') continue
      expect(r.value.code).toBe('EINVAL')
      expect(r.value.message).toMatch(/with the NUL removed/)
      expect(r.value.path).not.toContain('\u0000')
    }
  })

  it('every enumerated guard entry point is wrapped total', () => {
    const listed = [
      ...Object.values(PATH_FAMILIES).flatMap((e) => [...e]),
      ...READ_HELPERS,
    ]
    for (const name of listed) {
      const fn = (host as unknown as Record<string, unknown>)[name] as
        { isTotalGuard?: boolean } | undefined
      expect(fn, `guard entry point \`${name}\` is not exported`).toBeTruthy()
      expect(fn?.isTotalGuard,
        `guard entry point \`${name}\` is not wrapped total`).toBe(true)
    }
  })
})

// the worker module path used above, asserted to exist so a rename of the
// helper fails loudly rather than silently skipping the race.
it('the swapper worker module is present', () => {
  expect(fs.existsSync(fileURLToPath(
    new URL('./fs_confinement_swapper.ts', import.meta.url)))).toBe(true)
})

// ===========================================================================
// #3184: the EOUTSIDE refusal carries the caller's own path, never a fact about
// what lives outside the root (existence by case folding, symlink targets)
// ===========================================================================

describe('#3184: an outside path is refused with the caller\'s own spelling', () => {
  it('the guard and fsLexists/fsIsDir answer in one form for an existing and a missing outside path', () => {
    const alias = path.join(base, 'alias')
    fs.symlinkSync(outside, alias)
    const existing = path.join(alias, 'canary.txt')
    const missing = path.join(alias, 'no_such_file.txt')
    for (const given of [existing, missing]) {
      let caught: unknown
      try { resolveWithin(given) } catch (e) { caught = e }
      expect(caught).toBeInstanceOf(FsOpError)
      const err = caught as FsOpError
      expect(err.code).toBe('EOUTSIDE')
      expect(err.path).toBe(given)
      expect(err.path).not.toContain(outside)
      for (const r of [host.fsLexists(given), host.fsIsDir(given)]) {
        expect(r.kind).toBe('Err')
        if (r.kind !== 'Err') return
        expect(r.value.code).toBe('EOUTSIDE')
        expect(r.value.message).toBe('path escapes the session workspace root')
        expect(r.value.path).toBe(given)
      }
    }
  })

  it('an inside path still resolves to its real path', () => {
    fs.writeFileSync(inWs('here.txt'), 'x\n')
    expect(resolveWithin('here.txt')).toBe(inWs('here.txt'))
  })
})

// ===========================================================================
// #3235: a dangling symlink whose target is OUTSIDE the root must answer like a
// link to an existing outside path, not like an in-root missing leaf. Existence
// of an outside path otherwise leaks through Ok versus Err.
// ===========================================================================

describe('#3235: a dangling outside symlink is refused, not resolved inward', () => {
  it('the guard and fsLexists refuse a dangling link to an outside target', () => {
    fs.symlinkSync(outWs('does-not-exist.txt'), inWs('dangling_out'))
    fs.symlinkSync(outWs('canary.txt'), inWs('existing_out'))

    const answers: Array<{ code: string; path: string }> = []
    for (const given of [inWs('dangling_out'), inWs('existing_out')]) {
      let caught: unknown
      try { resolveWithin(given) } catch (e) { caught = e }
      expect(caught).toBeInstanceOf(FsOpError)
      const err = caught as FsOpError
      answers.push({ code: err.code, path: err.path })
      expect(err.code).toBe('EOUTSIDE')
      expect(err.path).toBe(given)

      const r = host.fsLexists(given)
      expect(r.kind).toBe('Err')
      if (r.kind !== 'Err') return
      expect(r.value.code).toBe('EOUTSIDE')
      expect(r.value.path).toBe(given)
    }
    // the dangling leaf and the existing outside target answer in the same
    // form: a refusal naming the caller's path, never a fact about existence
    expect(answers[0].code).toBe(answers[1].code)
    expect(answers[0].path).toBe(inWs('dangling_out'))
  })

  it('a relative dangling target resolves against the link\'s real parent', () => {
    // `alias_root` is an INSIDE name that resolves to the root itself, so the
    // link physically lives at the root and its relative target climbs out of
    // the root. Joining that target against the spelled parent
    // (`.../alias_root/../outside/...`) would put the miss back inside the
    // jail; only resolving against the link's REAL parent refuses it.
    fs.symlinkSync(ws, inWs('alias_root'))
    fs.symlinkSync('../outside/does-not-exist.txt', inWs('alias_root/relative_dangling'))
    const given = inWs('alias_root/relative_dangling')
    let caught: unknown
    try { resolveWithin(given) } catch (e) { caught = e }
    expect(caught).toBeInstanceOf(FsOpError)
    expect((caught as FsOpError).code).toBe('EOUTSIDE')
    const r = host.fsLexists(given)
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EOUTSIDE')
  })
})

// ===========================================================================
// #3284: the dangling-link walk must resolve link TEXT one component at a time,
// as py's realpath does, and refuse a walk it cannot finish with the caller's
// path. Peers of the #3284 cases in tests/test_fs_confinement_escapes.py.
// ===========================================================================

/** The refusal `resolveWithin` and `fsLexists` give for `given`, asserted to
 * be the same EOUTSIDE naming the caller's own path. */
function expectOutsideRefusal(given: string): void {
  let caught: unknown
  try { resolveWithin(given) } catch (e) { caught = e }
  expect(caught).toBeInstanceOf(FsOpError)
  expect((caught as FsOpError).code).toBe('EOUTSIDE')
  expect((caught as FsOpError).path).toBe(given)
  const r = host.fsLexists(given)
  expect(r.kind).toBe('Err')
  if (r.kind !== 'Err') return
  expect(r.value.code).toBe('EOUTSIDE')
  expect(r.value.path).toBe(given)
}

describe('#3284: a `..` in link text applies to the resolved component', () => {
  it('answers the same whether or not the outside name exists', () => {
    // `inlink` leaves the root, so `<ws>/inlink/../X` is `<outside>/X` to the
    // kernel. Collapsing the `..` lexically turned it into `<ws>/X` whenever
    // the link dangled, so the answer told whether `<outside>/X` exists.
    fs.mkdirSync(outWs('deep'))
    fs.symlinkSync(outWs('deep'), inWs('inlink'))
    fs.symlinkSync(`${ws}/inlink/../X`, inWs('D'))
    const given = inWs('D/x')
    expectOutsideRefusal(given)        // `<outside>/X` absent
    fs.mkdirSync(outWs('X'))
    expectOutsideRefusal(given)        // `<outside>/X` present
    fs.rmdirSync(outWs('X'))
    fs.writeFileSync(outWs('X'), 'x\n')
    expectOutsideRefusal(given)        // `<outside>/X` a file
  })

  it('a `..` in link text that comes back inside still resolves inside', () => {
    fs.mkdirSync(inWs('sub'))
    fs.symlinkSync(inWs('sub'), inWs('sublink'))
    fs.symlinkSync(`${ws}/sublink/../missing`, inWs('back'))
    expect(resolveWithin(inWs('back/leaf'))).toBe(inWs('missing/leaf'))
  })
})

describe('#3284: a walk that cannot finish is refused with the caller\'s path', () => {
  it('an inside link into an outside symlink cycle is EOUTSIDE, not ELOOP', () => {
    fs.symlinkSync(outWs('c2'), outWs('c1'))
    fs.symlinkSync(outWs('c1'), outWs('c2'))
    fs.symlinkSync(outWs('c1'), inWs('cyc'))
    for (const given of [inWs('cyc'), inWs('cyc/x')]) expectOutsideRefusal(given)
  })

  it('a link chain past the 40-link budget is EOUTSIDE, not ELOOP', () => {
    // l0 -> l1 -> ... -> l44 -> <outside>/end, every link outside the root
    for (let i = 0; i < 45; i++) {
      fs.symlinkSync(i === 44 ? outWs('end') : outWs(`l${i + 1}`), outWs(`l${i}`))
    }
    fs.symlinkSync(outWs('l0'), inWs('chain'))
    for (const given of [inWs('chain'), inWs('chain/x')]) expectOutsideRefusal(given)
  })
})

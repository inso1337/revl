// Scoped workspace roots (issue #3919), ts tier: the fs write guard's root can
// be narrowed to a scope smaller than the process — a session or fiber — so two
// sessions under one process root are confined apart by revl itself. Peer of
// tests/test_fs_scoped_roots_3919.py.
//
// `REVL_FS_WORKSPACE` is still the PROCESS root (unchanged). The new piece is
// `narrowWorkspaceRoot` in ../revl_fs_ts.ts: it binds a narrower root to the
// current async scope (AsyncLocalStorage, so whatever the scope starts
// inherits it), validates it against the root already in force — never wider
// than the process root, refused BY NAME with ESCOPE when it would widen — and
// while active makes `workspaceRoot()` return the narrowed root, so the whole
// jail confines to it. A process-wide registry of ACTIVE scoped roots lets a
// refusal name the sibling session root containing the refused target.
//
// The acceptance scenario: two sessions with SIBLING roots under one process
// root; session A's `fsWrite` into session B's root is refused by the guard
// itself, with the refusal naming both roots. On the base revision
// `narrowWorkspaceRoot` does not exist and these tests fail.
import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import {
  narrowWorkspaceRoot, processWorkspaceRoot, resolveWithin, scopedWorkspaceRoot,
  workspaceRoot, fsWrite, ConfinementError,
} from '../revl_fs_ts.ts'

let base: string
let proc: string
let rootA: string
let rootB: string
let saved: string | undefined

const real = (p: string): string => fs.realpathSync.native(p)

beforeEach(() => {
  base = fs.realpathSync.native(fs.mkdtempSync(path.join(os.tmpdir(), 'revl-scoped-')))
  proc = path.join(base, 'proc')
  rootA = path.join(proc, 'sessionA')
  rootB = path.join(proc, 'sessionB')
  fs.mkdirSync(proc)
  fs.mkdirSync(rootA)
  fs.mkdirSync(rootB)
  fs.writeFileSync(path.join(rootB, 'secret.txt'), "session B's bytes\n")
  saved = process.env.REVL_FS_WORKSPACE
  process.env.REVL_FS_WORKSPACE = proc
})

afterEach(() => {
  if (saved === undefined) delete process.env.REVL_FS_WORKSPACE
  else process.env.REVL_FS_WORKSPACE = saved
  fs.rmSync(base, { recursive: true, force: true })
})

/** Run session B's scope concurrently with session A's, the way one process
 * hosts two sessions: B's `narrowWorkspaceRoot` is active (its async fn
 * pending) while A writes. */
async function withSessionBActive<T>(fn: () => Promise<T> | T): Promise<T> {
  let bEntered!: () => void
  const entered = new Promise<void>((r) => { bEntered = r })
  const bSession = narrowWorkspaceRoot(rootB, async () => {
    bEntered()
    await new Promise((r) => setTimeout(r, 300))
    return 'B done'
  })
  await entered
  try {
    return await fn()
  } finally {
    await bSession
  }
}

describe('scoped workspace roots (issue #3919)', () => {
  it('leaves the process-root behaviour unchanged when no scope is active', () => {
    expect(workspaceRoot()).toBe(real(proc))
    expect(scopedWorkspaceRoot()).toBeUndefined()
    const r = fsWrite(path.join(rootB, 'from_process_root.txt'), 'broad write')
    expect(r.kind).toBe('Ok')
    expect(fs.readFileSync(path.join(rootB, 'from_process_root.txt'), 'utf8')).toBe('broad write')
  })

  it('refuses session A writing into session B\'s root, naming both roots', async () => {
    const r = await withSessionBActive(() =>
      narrowWorkspaceRoot(rootA, () =>
        fsWrite(path.join(rootB, 'secret.txt'), 'ATTACKER BYTES')))
    expect(r.kind).toBe('Err')
    if (r.kind !== 'Err') return
    expect(r.value.code).toBe('EOUTSIDE')
    expect(r.value.message).toContain(real(rootA))
    expect(r.value.message).toContain(real(rootB))
    // B's file is untouched
    expect(fs.readFileSync(path.join(rootB, 'secret.txt'), 'utf8')).toBe("session B's bytes\n")
  })

  it('inherits the narrowed root into what the scope starts', async () => {
    const [refused, allowed] = await withSessionBActive(() =>
      narrowWorkspaceRoot(rootA, async () => {
        // a promise chain started inside the scope inherits it
        const child = (async () => {
          expect(workspaceRoot()).toBe(real(rootA))
          return fsWrite(path.join(rootB, 'secret.txt'), 'X')
        })()
        const intoB = await child
        const intoA = fsWrite('own.txt', 'mine')
        return [intoB, intoA] as const
      }))
    expect(refused.kind).toBe('Err')
    if (refused.kind === 'Err') {
      expect(refused.value.code).toBe('EOUTSIDE')
      expect(refused.value.message).toContain(real(rootA))
      expect(refused.value.message).toContain(real(rootB))
    }
    expect(allowed.kind).toBe('Ok')
    expect(fs.readFileSync(path.join(rootA, 'own.txt'), 'utf8')).toBe('mine')
    expect(fs.readFileSync(path.join(rootB, 'secret.txt'), 'utf8')).toBe("session B's bytes\n")
  })

  it('refuses by name a scope root wider than the root in force', () => {
    expect(() => narrowWorkspaceRoot(base, () => undefined)).toThrow(ConfinementError)
    try {
      narrowWorkspaceRoot(base, () => undefined)
      expect.unreachable('widening must be refused')
    } catch (e) {
      const err = e as ConfinementError
      expect(err.code).toBe('ESCOPE')
      expect(err.message).toContain(real(base))
      expect(err.message).toContain(real(proc))
    }
    // and from inside a session scope, widening back out is refused too
    narrowWorkspaceRoot(rootA, () => {
      try {
        narrowWorkspaceRoot(proc, () => undefined)
        expect.unreachable('widening must be refused')
      } catch (e) {
        const err = e as ConfinementError
        expect(err.code).toBe('ESCOPE')
        expect(err.message).toContain(real(proc))
        expect(err.message).toContain(real(rootA))
      }
    })
  })

  it('confines a nested scope further, and restores the enclosing root after', () => {
    const sub = path.join(rootA, 'sub')
    fs.mkdirSync(sub)
    narrowWorkspaceRoot(rootA, () => {
      expect(workspaceRoot()).toBe(real(rootA))
      narrowWorkspaceRoot(sub, () => {
        expect(workspaceRoot()).toBe(real(sub))
        expect(() => resolveWithin(path.join(rootA, 'other.txt'))).toThrow(ConfinementError)
        try {
          resolveWithin(path.join(rootA, 'other.txt'))
        } catch (e) {
          expect((e as ConfinementError).code).toBe('EOUTSIDE')
          expect((e as ConfinementError).message).toContain(real(sub))
        }
      })
      expect(workspaceRoot()).toBe(real(rootA))
    })
    expect(workspaceRoot()).toBe(real(proc))
    expect(scopedWorkspaceRoot()).toBeUndefined()
    expect(processWorkspaceRoot()).toBe(real(proc))
  })
})

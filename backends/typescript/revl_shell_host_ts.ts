// Node-tier host for `stdlib/shell.rvl`'s process table (issue #3511), the peer
// of the table in backends/python/revl_shell_host.py: the same rules, the same
// bounds, the same refusal sentences. Each `ProcHost` extern is one `@ts ref`
// into this module (the `stdlib/socket.rvl` door).
//
// A revl call on this tier is synchronous, and node only learns that a child
// ended, or reads its pipes, on an event loop. So each table owns one worker
// thread with its own loop: it spawns the children, drains their output as it
// comes (a child nobody reads never blocks on a full pipe), enforces each
// command's bound and signals process groups. The externs talk to it with a
// blocking call (`Atomics.wait` on a shared counter, then
// `receiveMessageOnPort`), bounded by the command's own bound.
//
// Before anything reaches the worker, `plan` checks the command against the
// row. `allow` is written in the boot contract's bound grammar: an absolute
// argv[0] is admitted by an `under` prefix (the boot contract's lexical rule)
// or an `in` listing, and the normalised path checked is the one executed; a
// bare name is admitted by an `in` listing and resolved on the absolute
// entries of revl's own PATH; a relative path is refused. The bound is above 0
// and at most 24 hours. The working directory is stated (the command's
// absolute `cwd` or the row's `cwd_under`) and, resolved with its symlinks,
// stays under `cwd_under` when that is set. Environment names are names. A
// refused command is never forked.
//
// Each child is spawned `detached` (its own session and process group, the
// leader's pid as the group id) with stdin ignored, from an argv array with no
// shell. Signals go to the group (`process.kill(-pgid, ...)`).
//
// Crash residue: the worker writes the groups the table holds to the same
// sidecar file the py table writes (`<state>/revl/proc/<session>.pgids`, see
// `stateDir`), when it starts a child and when it lets one go, and the close
// removes it, so `revl recover --procs` can report and end the groups a killed
// revl left running. No file is kept when the state directory is under
// `cwd_under` or the file workspace root, where a record could be planted.

import * as fs from 'node:fs'
import * as os from 'node:os'
import * as path from 'node:path'
import { MessageChannel, type MessagePort, SHARE_ENV, Worker, receiveMessageOnPort } from 'node:worker_threads'

/** What each captured stream keeps (bytes); past it bytes are dropped. */
export const OUT_BOUND = 16 * 1024 * 1024
/** A close sends TERM to each live group, waits this long (ms), then KILL. */
export const CLOSE_GRACE_MS = 1000
/** How long (ms) a finished leader's output may still take to arrive. */
export const DRAIN_GRACE_MS = 1000

export interface Cmd {
  argv: string[]
  cwd: string
  env: Map<string, string> | Record<string, string>
  inherit_env: boolean
  timeout_ms: bigint | number
  merge_err: boolean
}

export interface Raw {
  ok: boolean
  why: string
  kind: string
  code: bigint
  out: string
  err: string
  ms: bigint
  child: bigint
  done: boolean
}

export interface ResidueRecord { pgid: number, argv0: string, leader: 'running' | 'reaped', line?: string, noSidecar?: string }

/** One `allow` entry as the compiler lowers the boot contract's bound
 * grammar: `under "<prefix>"` and `in [...]`. */
export type Bound = { kind: 'under', prefix: string } | { kind: 'in', values: string[] }

type Checked = { kind: 'under', prefix: string } | { kind: 'in', values: string[] }

export interface Table {
  allow: Checked[]
  cwdUnder: string
  sidecar: string | null
  /** why the table keeps no sidecar, or '' */
  noSidecar: string
  closed: boolean
  worker: Worker
  port: MessagePort
  counter: Int32Array
  seq: number
}

interface Planned {
  program: string
  argv: string[]
  cwd: string
  env: Record<string, string>
  timeoutMs: number
  mergeErr: boolean
}

// ------------------------------------------------------------------ the checks

/** The longest bound a command may state: 24 hours. */
export const MAX_TIMEOUT_MS = 24 * 60 * 60 * 1000

/** Why `value` escapes `under "<prefix>"`, or null: the boot contract's lexical
 * rule (no `..` segment, absolute only under an absolute prefix). */
export function under(value: string, prefix: string): string | null {
  const parts = value.replace(/\\/g, '/').split('/').filter((p) => p !== '')
  if (parts.some((p) => p === '..')) return 'it walks up out of the prefix with `..`'
  if (path.isAbsolute(value) !== path.isAbsolute(prefix)) {
    return 'one of the two is absolute and the other is not'
  }
  const v = path.normalize(value).replace(/\/+$/, '') || '/'
  const p = path.normalize(prefix).replace(/\/+$/, '') || '/'
  if (v === p || v.startsWith(p === '/' ? '/' : p + '/')) return null
  return 'it is outside the prefix'
}

const q = (s: string) => JSON.stringify(s)

/** The row's `allow`, checked; throws, which fails the row's acquire by name.
 * An `under` prefix must be absolute; an `in` value is a bare name or an
 * absolute path, never a relative path a working directory could redirect. */
function bounds(allow: unknown): Checked[] {
  const out: Checked[] = []
  for (const entry of (allow ?? []) as Record<string, unknown>[]) {
    const kind = entry && typeof entry === 'object' ? entry.kind : undefined
    if (kind === 'under' && typeof entry.prefix === 'string') {
      if (!path.isAbsolute(entry.prefix)) {
        throw new Error(`allow: \`under "${entry.prefix}"\` is a relative prefix; a prefix is an absolute path`)
      }
      out.push({ kind: 'under', prefix: entry.prefix })
    } else if (kind === 'in' && Array.isArray(entry.values)) {
      for (const value of entry.values) {
        if (typeof value !== 'string' || value === '') {
          throw new Error(`allow: \`in\` holds ${q(String(value))}, which is not a program name or path`)
        }
        if (value.includes('/') && !path.isAbsolute(value)) {
          throw new Error(`allow: \`in\` holds ${q(value)}, a relative path; name a program or give an absolute path`)
        }
      }
      out.push({ kind: 'in', values: (entry.values as string[]).map((v) => (v.includes('/') ? path.normalize(v) : v)) })
    } else {
      throw new Error(`allow: ${q(JSON.stringify(entry))} is not a bound; write \`under "<prefix>"\` or \`in [...]\``)
    }
  }
  return out
}

function renderAllow(allow: Checked[]): string {
  if (allow.length === 0) return "nothing (the row's `allow` is empty)"
  return allow.map((b) => (b.kind === 'under' ? `under "${b.prefix}"`
    : `in [${b.values.map(q).join(', ')}]`)).join(', ')
}

function envPairs(env: Cmd['env'] | undefined): [string, string][] {
  if (env === undefined || env === null) return []
  if (env instanceof Map) return [...env.entries()].map(([k, v]) => [String(k), String(v)])
  return Object.entries(env).map(([k, v]) => [String(k), String(v)])
}

/** `name` on the absolute entries of the PATH of the process running revl, as
 * an absolute path. A relative entry (`.`, `bin`) is skipped: it would be read
 * against the working directory the command chooses. */
function which(name: string): string | null {
  for (const dir of (process.env.PATH ?? '/usr/bin:/bin').split(path.delimiter)) {
    if (dir === '' || !path.isAbsolute(dir)) continue
    const candidate = path.resolve(dir, name)
    try {
      if (fs.statSync(candidate).isFile()) {
        fs.accessSync(candidate, fs.constants.X_OK)
        return candidate
      }
    } catch { /* not here */ }
  }
  return null
}

/** The absolute path to execute for argv[0], or the refusal. A path must be
 * absolute and is admitted by an `under` prefix or an `in` listing; the
 * normalised path that was checked is the one executed. A bare name is
 * admitted only by an `in` listing it and is looked up now on revl's own PATH
 * (`which`), never on the PATH the command gives its child. */
function programOf(allow: Checked[], argv0: string): { program: string } | string {
  const refused = `argv[0] ${q(argv0)} is outside the row's allow bound: it admits ${renderAllow(allow)}`
  if (argv0.includes('/')) {
    if (!path.isAbsolute(argv0)) return `argv[0] ${q(argv0)} is a relative path; give an absolute path or a bare name`
    if (argv0.split('/').includes('..')) return refused
    const p = path.normalize(argv0)
    for (const b of allow) {
      if (b.kind === 'under' && under(p, b.prefix) === null) return { program: p }
      if (b.kind === 'in' && b.values.includes(p)) return { program: p }
    }
    return refused
  }
  if (!allow.some((b) => b.kind === 'in' && b.values.includes(argv0))) return refused
  const found = which(argv0)
  if (found === null) return `argv[0] ${q(argv0)} is not found on the PATH of the revl process`
  return { program: found }
}

/** Check one command against the row; a string is the refusal. Nothing here
 * forks. */
export function plan(table: Table, cmd: Cmd): Planned | string {
  const argv = (cmd.argv ?? []).map(String)
  if (argv.length === 0 || argv[0] === '') return 'argv is empty: name the program as argv[0]'
  if (argv.some((a) => a.includes('\0'))) return 'an argv item holds a NUL byte'
  const got = programOf(table.allow, argv[0])
  if (typeof got === 'string') return got
  const timeoutMs = Number(cmd.timeout_ms ?? 0)
  if (!(timeoutMs > 0)) return 'timeout_ms must be above 0: there is no unbounded run'
  if (timeoutMs > MAX_TIMEOUT_MS) {
    return `timeout_ms ${String(cmd.timeout_ms)} is above the ${MAX_TIMEOUT_MS} ms (24 hour) maximum`
  }
  let cwd = String(cmd.cwd ?? '')
  if (cwd === '') {
    if (table.cwdUnder === '') {
      return "no working directory: set the command's cwd or the row's cwd_under"
    }
    cwd = table.cwdUnder
  } else {
    if (!path.isAbsolute(cwd) || cwd.includes('\0')) return `cwd ${q(cwd)} is not an absolute path`
    if (cwd.split('/').includes('..')) return `cwd ${q(cwd)} walks up with \`..\``
    // Resolved, symlinks included, so a link inside `cwd_under` cannot lead
    // out of it; the resolved directory is the one the child gets.
    const given = cwd
    try { cwd = fs.realpathSync(cwd) } catch { cwd = path.normalize(cwd) }
    if (table.cwdUnder !== '') {
      const why = under(cwd, table.cwdUnder)
      if (why !== null) return `cwd ${q(given)} is outside the row's cwd_under "${table.cwdUnder}": ${why}`
    }
  }
  const env: Record<string, string> = cmd.inherit_env ? { ...process.env } as Record<string, string> : {}
  for (const [key, value] of envPairs(cmd.env)) {
    if (key === '' || key.includes('=') || key.includes('\0') || value.includes('\0')) {
      return `env key ${q(key)} is not a variable name`
    }
    env[key] = value
  }
  return { program: got.program, argv, cwd, env, timeoutMs, mergeErr: Boolean(cmd.merge_err) }
}

// ------------------------------------------------------------------ the worker

// CommonJS, evaluated in the table's worker thread. It owns every child.
const WORKER = String.raw`
const { workerData, parentPort } = require('node:worker_threads')
const { spawn } = require('node:child_process')
const { constants } = require('node:os')
const fs = require('node:fs')
const pathMod = require('node:path')
const { counter, port, bound, closeGrace, drainGrace, opened, cwdUnder } = workerData
let sidecar = workerData.sidecar
let noSidecar = ''
${resolveExisting.toString()}
${containedWhy.toString()}
const flag = new Int32Array(counter)
const children = new Map()
let nextId = 1
let spawned = 0
let tmpSeq = 0

// The groups this table holds, in the sidecar format the py table writes and
// revl recover --procs reads. A fresh file (created exclusively, owner only)
// is renamed over the old one.
function writeSidecar() {
  if (!sidecar) return
  // a workspace root set since the open: the record could now be planted
  const why = containedWhy(fs, pathMod, pathMod.dirname(sidecar), cwdUnder,
                           process.env.REVL_FS_WORKSPACE || '')
  if (why !== null) {
    dropSidecar()
    sidecar = null
    noSidecar = why
    process.stderr.write('revl: process sidecar not written (' + why + '); ' +
      "a crash would leave this table's children unreported\n")
    return
  }
  const groups = [...children.values()].map((c) => ({
    pgid: c.pgid, argv0: c.argv0, program: c.program,
    started: c.before / 1000, spawned: c.spawnedAt / 1000,
  }))
  const doc = { revl_proc: 1, owner: { pid: process.pid, opened }, groups }
  const dir = pathMod.dirname(sidecar)
  try {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    const tmp = pathMod.join(dir, '.tmp-' + process.pid + '-' + (++tmpSeq) + '-' +
      Math.random().toString(36).slice(2) + '.pgids')
    fs.writeFileSync(tmp, JSON.stringify(doc), { flag: 'wx', mode: 0o600 })
    fs.renameSync(tmp, sidecar)
  } catch (e) {
    process.stderr.write('revl: process sidecar ' + sidecar + ' not updated (' +
      (e.code || e.message) + ')\n')
  }
}

function dropSidecar() {
  if (!sidecar) return
  try { fs.unlinkSync(sidecar) } catch (e) {}
  try { fs.rmdirSync(pathMod.dirname(sidecar)) } catch (e) {}
}

const signum = (name) => (name ? constants.signals[name] || 0 : 0)
function killpg(pgid, sig) {
  try { process.kill(-pgid, sig); return true } catch (e) { return false }
}
const alive = (pgid) => killpg(pgid, 0)
const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

class Stream {
  constructor(src) {
    this.chunks = []; this.size = 0; this.dropped = 0; this.done = false
    this.ended = new Promise((resolve) => {
      if (!src) { this.done = true; resolve(); return }
      src.on('data', (chunk) => this.push(chunk))
      const end = () => {
        if (this.done) return
        this.done = true
        if (this.dropped) this.append(Buffer.from('\n[' + this.dropped +
          ' bytes dropped past the ' + bound + '-byte capture bound]\n'))
        resolve()
      }
      src.on('end', end); src.on('close', end); src.on('error', end)
    })
  }
  append(buf) { this.chunks.push(buf); this.size += buf.length }
  push(chunk) {
    // bounded by what is held now: take() frees room
    const room = Math.max(0, bound - this.size)
    if (room > 0) this.append(chunk.subarray(0, room))
    this.dropped += Math.max(0, chunk.length - room)
  }
  take(most) {
    const all = Buffer.concat(this.chunks)
    let n = most === undefined ? all.length : Math.min(Math.max(0, most), all.length)
    if (n > 0 && n < all.length) {
      let back = n
      while (back > 0 && back > n - 4 && (all[back] & 0xC0) === 0x80) back--
      if (back > 0) n = back
    }
    const rest = all.subarray(n)
    this.chunks = rest.length ? [Buffer.from(rest)] : []
    this.size = rest.length
    return all.subarray(0, n).toString('utf8')
  }
  settle(ms) { return Promise.race([this.ended, sleep(ms)]) }
}

function launch(p) {
  return new Promise((resolve) => {
    let proc
    const before = Date.now()
    try {
      proc = spawn(p.program, p.argv.slice(1), {
        argv0: p.argv[0], cwd: p.cwd, env: p.env, detached: true, shell: false,
        stdio: ['ignore', 'pipe', 'pipe'],
      })
    } catch (e) {
      resolve({ why: 'could not start ' + JSON.stringify(p.argv[0]) + ': ' + (e.code || e.message) })
      return
    }
    proc.once('error', (e) => {
      if (proc.pid === undefined) {
        resolve({ why: 'could not start ' + JSON.stringify(p.argv[0]) + ': ' + (e.code || e.message) })
      }
    })
    proc.once('spawn', () => {
      spawned++
      const c = {
        id: nextId++, proc, pgid: proc.pid, argv0: p.argv[0], started: Date.now(),
        timedOut: false, exit: null, endedMs: 0,
        program: p.program, before, spawnedAt: Date.now(),
      }
      c.out = new Stream(proc.stdout)
      c.err = new Stream(p.mergeErr ? null : proc.stderr)
      if (p.mergeErr) proc.stderr.on('data', (chunk) => c.out.push(chunk))
      c.exited = new Promise((done) => proc.once('exit', (code, sig) => {
        c.exit = { code, sig }
        c.endedMs = Date.now() - c.started
        clearTimeout(c.timer)
        done()
      }))
      c.timer = setTimeout(() => {
        if (c.exit !== null) return
        c.timedOut = true
        killpg(c.pgid, 'SIGKILL')
      }, p.timeoutMs)
      children.set(c.id, c)
      writeSidecar()
      resolve({ child: c })
    })
  })
}

function outcome(c) {
  let kind = 'exited', code = 0
  if (c.timedOut) kind = 'timed_out'
  else if (c.exit && c.exit.sig) { kind = 'signaled'; code = signum(c.exit.sig) }
  else code = c.exit ? (c.exit.code || 0) : 0
  return { kind, code, out: c.out.take(), err: c.err.take(), ms: c.endedMs }
}

const NOTHING = { kind: '', code: 0, out: '', err: '', ms: 0 }
const fail = (why) => ({ ok: false, why, ...NOTHING, child: 0, done: false })
const ok = (o, child, done) => ({ ok: true, why: '', ...o, child, done })

async function runOne(p) {
  if (typeof p === 'string') return fail(p)
  const got = await launch(p)
  if (got.why) return fail(got.why)
  const c = got.child
  await c.exited
  // run owns the whole group for its whole life: what the leader left behind
  // is killed before the outcome is returned.
  killpg(c.pgid, 'SIGKILL')
  await Promise.all([c.out.settle(drainGrace), c.err.settle(drainGrace)])
  children.delete(c.id)
  writeSidecar()
  return ok(outcome(c), 0, true)
}

async function runAll(ps, atMost) {
  const results = new Array(ps.length)
  let next = 0
  const lane = async () => {
    while (next < ps.length) { const i = next++; results[i] = await runOne(ps[i]) }
  }
  const width = Math.max(1, Math.min(atMost || 1, ps.length))
  await Promise.all(Array.from({ length: width }, lane))
  return results
}

async function close() {
  const all = [...children.values()]
  const live = []
  for (const c of all) {
    clearTimeout(c.timer)
    const running = c.exit === null
    // A reaped leader's group id is probed too. While a member is alive the id
    // stays allocated to this group; once it is empty a new group could take
    // the id between the probe and the kill. wait forgets a finished
    // child whose group is empty, which keeps that window to children nobody
    // waited on.
    if (running || alive(c.pgid)) {
      live.push({ c, leader: running ? 'running' : 'reaped' })
      killpg(c.pgid, 'SIGTERM')
      killpg(c.pgid, 'SIGCONT')
    }
  }
  const deadline = Date.now() + closeGrace
  for (const { c } of live) {
    while (Date.now() < deadline && (c.exit === null || alive(c.pgid))) await sleep(10)
    killpg(c.pgid, 'SIGKILL')
  }
  await Promise.all(all.map((c) => Promise.race([c.exited, sleep(closeGrace)])))
  children.clear()
  dropSidecar()
  return live.map(({ c, leader }) => noSidecar
    ? { pgid: c.pgid, argv0: c.argv0, leader, noSidecar }
    : { pgid: c.pgid, argv0: c.argv0, leader })
}

async function handle(m) {
  switch (m.op) {
    case 'run': return runOne(m.plan)
    case 'run_all': return runAll(m.plans, m.atMost)
    case 'start': {
      if (typeof m.plan === 'string') return fail(m.plan)
      const got = await launch(m.plan)
      return got.why ? fail(got.why) : ok(NOTHING, got.child.id, false)
    }
    case 'signal': {
      const c = children.get(m.child)
      const sig = { Term: 'SIGTERM', Kill: 'SIGKILL', Stop: 'SIGSTOP', Cont: 'SIGCONT' }[m.sig]
      if (!c || !sig) return false
      if (c.exit !== null && !alive(c.pgid)) return false
      return killpg(c.pgid, sig)
    }
    case 'wait': {
      const c = children.get(m.child)
      if (!c) return fail('no child ' + m.child + ' in this table')
      if (c.exit === null) await Promise.race([c.exited, sleep(Math.max(0, m.ms))])
      if (c.exit === null) return ok(NOTHING, c.id, false)
      await Promise.all([c.out.settle(drainGrace), c.err.settle(drainGrace)])
      const o = outcome(c)
      // A finished child is forgotten, its buffers with it, unless members of
      // its group are still alive: then the close needs it for the residue check.
      if (!alive(c.pgid)) { children.delete(c.id); writeSidecar() }
      return ok(o, c.id, true)
    }
    case 'read_out': {
      const c = children.get(m.child)
      return c ? c.out.take(Math.max(0, m.most)) : ''
    }
    case 'close': return close()
    case 'spawned': return spawned
  }
  return null
}

function answer(seq, reply) {
  port.postMessage({ seq, reply })
  Atomics.add(flag, 0, 1)
  Atomics.notify(flag, 0)
}

parentPort.on('message', async (m) => {
  let reply
  try { reply = await handle(m) } catch (e) { reply = { thrown: String(e && e.stack || e) } }
  answer(m.seq, reply)
})
answer(0, 'ready')
`

function call(table: Table, message: Record<string, unknown>, budgetMs: number): unknown {
  const seq = ++table.seq
  const seen = Atomics.load(table.counter, 0)
  table.worker.postMessage({ ...message, seq })
  return answered(table, seq, seen, String(message.op), budgetMs)
}

function answered(table: Table, seq: number, seen: number, op: string, budgetMs: number): unknown {
  const deadline = Date.now() + budgetMs
  for (;;) {
    for (let got = receiveMessageOnPort(table.port); got; got = receiveMessageOnPort(table.port)) {
      const m = got.message as { seq: number, reply: unknown }
      if (m.seq !== seq) continue        // the late answer of a call that gave up
      const reply = m.reply as { thrown?: string } | null
      if (reply && typeof reply === 'object' && 'thrown' in reply) {
        throw new Error(`the process table failed: ${reply.thrown}`)
      }
      return m.reply
    }
    const left = deadline - Date.now()
    if (left <= 0) throw new Error(`the process table did not answer \`${op}\` in ${budgetMs} ms`)
    Atomics.wait(table.counter, 0, seen, left)
    seen = Atomics.load(table.counter, 0)
  }
}

function toRaw(r: Record<string, unknown>): Raw {
  return {
    ok: Boolean(r.ok), why: String(r.why ?? ''), kind: String(r.kind ?? ''),
    code: BigInt(Number(r.code ?? 0)), out: String(r.out ?? ''), err: String(r.err ?? ''),
    ms: BigInt(Number(r.ms ?? 0)), child: BigInt(Number(r.child ?? 0)), done: Boolean(r.done),
  }
}

function refused(why: string): Raw {
  return toRaw({ ok: false, why })
}

// Slack past a command's own bound for the worker to kill, drain and answer.
const SLACK_MS = CLOSE_GRACE_MS + DRAIN_GRACE_MS + 5000

// ------------------------------------------------------------ the pgid sidecar

export const SIDECAR_SUFFIX = '.pgids'
let sessions = 0

/** `revl/proc` under the user's state directory (`$XDG_STATE_HOME`, else
 * `~/.local/state`). */
export function stateDir(): string {
  const state = process.env.XDG_STATE_HOME || path.join(os.homedir(), '.local', 'state')
  return path.join(state, 'revl', 'proc')
}

/** Why `dir` cannot hold a sidecar, or null; it is made (owner only) when
 * missing. */
function unusable(dir: string): string | null {
  try {
    fs.mkdirSync(dir, { recursive: true, mode: 0o700 })
    const info = fs.lstatSync(dir)
    const uid = typeof process.geteuid === 'function' ? process.geteuid() : info.uid
    if (!info.isDirectory() || info.uid !== uid) return `${dir} is not a directory this user owns`
    if (info.mode & 0o077) fs.chmodSync(dir, 0o700)   // owner only, as recover requires
    fs.accessSync(dir, fs.constants.W_OK | fs.constants.X_OK)
  } catch (e) {
    return (e as Error).message
  }
  return null
}

/** `p` with every symlink resolved the way the kernel walks it: one component
 * at a time from the root, each link's target read and walked in its place (a
 * relative target from the link's real parent), `..` taken from the real
 * path. A component that does not exist yet, and the rest after it, are
 * appended as written, so a state directory not made yet is placed where its
 * symlinked parents lead. A chain past 40 links is left as written (the
 * kernel refuses it). The py table uses the same rule. It uses only its
 * arguments, because its text is also the worker's copy (see WORKER). */
function resolveExisting(fsm: typeof fs, pm: typeof path, p: string): string {
  const pending = pm.resolve(p).split(pm.sep)
  let resolved = pm.sep
  let hops = 0
  while (pending.length > 0) {
    const name = pending.shift() as string
    if (name === '' || name === '.') continue
    if (name === '..') { resolved = pm.dirname(resolved); continue }
    const candidate = pm.join(resolved, name)
    let target: string | null = null
    try { target = fsm.readlinkSync(candidate) } catch {}   // not a link, or not there yet
    if (target !== null && hops < 40) {
      hops += 1
      if (pm.isAbsolute(target)) resolved = pm.sep
      pending.unshift(...target.split(pm.sep))
      continue
    }
    resolved = candidate
  }
  return resolved
}

/** Why the state directory is reachable from where the table's children or
 * the program's file capability write (`cwdUnder`, the `REVL_FS_WORKSPACE`
 * root), or null. A record there could be planted by them, so none is kept.
 * The directory counts as inside a root when it is, written (normalised) or
 * resolved, at or under that root written or resolved: a state home routed
 * through a link inside the root is refused too. Checked when the table opens
 * and by the worker before every sidecar write (a root set since the open);
 * like `resolveExisting` its text is shared. */
function containedWhy(fsm: typeof fs, pm: typeof path, dir: string, cwdUnder: string,
                      workspace: string): string | null {
  const written = pm.resolve(dir)
  const state = resolveExisting(fsm, pm, dir)
  const inside = (q: string, r: string): boolean =>
    q === r || q.startsWith(r.endsWith(pm.sep) ? r : r + pm.sep)
  const roots: [string, string][] = [['cwd_under', cwdUnder], ['the file workspace root', workspace]]
  for (const [label, given] of roots) {
    if (given === '') continue
    for (const r of [...new Set([pm.resolve(given), resolveExisting(fsm, pm, given)])].sort()) {
      for (const shown of [...new Set([state, written])]) {
        if (inside(shown, r)) {
          return 'the state directory ' + shown + ' is inside ' + label + ' ' + r +
            ', where a record could be planted'
        }
      }
    }
  }
  return null
}

const NO_SIDECAR = (why: string): string => `revl: process sidecar not written (${why}); ` +
  'a crash would leave this table\'s children unreported\n'

/** The table's sidecar file in `stateDir()`, and '' or why there is none. No
 * file, with one line on stderr, when that directory cannot be used or is
 * inside `cwdUnder` or the file workspace root. The sidecar is what recovery
 * reads after a crash, not a gate. */
function sidecarPath(cwdUnder: string): [string | null, string] {
  const dir = stateDir()
  const why = containedWhy(fs, path, dir, cwdUnder, process.env.REVL_FS_WORKSPACE ?? '') ??
    unusable(dir)
  if (why !== null) {
    process.stderr.write(NO_SIDECAR(why))
    return [null, why]
  }
  return [path.join(dir, `${process.pid}-${Date.now()}-${++sessions}${SIDECAR_SUFFIX}`), '']
}

// ------------------------------------------------------------------ the externs

export function openTable(allow: Bound[], cwdUnder: string): Table {
  const checked = bounds(allow)
  let root = String(cwdUnder ?? '')
  if (root !== '' && !path.isAbsolute(root)) throw new Error(`cwd_under ${q(root)} is not an absolute path`)
  // resolved once, so the check in `plan` compares resolved paths
  if (root !== '') { try { root = fs.realpathSync(root) } catch { root = path.normalize(root) } }
  const [sidecar, noSidecar] = sidecarPath(root)
  const counter = new Int32Array(new SharedArrayBuffer(4))
  const { port1, port2 } = new MessageChannel()
  const worker = new Worker(WORKER, {
    eval: true,
    // the worker's code is CommonJS whatever flags the parent runs under
    // (`--input-type=module` would make it a module with no `require`)
    execArgv: [],
    workerData: { counter: counter.buffer, port: port2, bound: OUT_BOUND,
                  closeGrace: CLOSE_GRACE_MS, drainGrace: DRAIN_GRACE_MS,
                  sidecar, opened: Date.now() / 1000, cwdUnder: root },
    // the worker reads REVL_FS_WORKSPACE as it is when it writes the sidecar
    env: SHARE_ENV,
    transferList: [port2],
  })
  worker.unref()
  const table: Table = { allow: checked, cwdUnder: root, sidecar, noSidecar,
                         closed: false, worker, port: port1, counter, seq: 0 }
  // A worker that cannot start fails the row's activation here, by name,
  // rather than the first command later.
  try {
    answered(table, 0, 0, 'open', SLACK_MS)
  } catch (error) {
    void worker.terminate()
    port1.close()
    throw error
  }
  return table
}

/** The child groups closes killed, oldest first (the teardown residue), on
 * `globalThis.__revlProcResidue` so the runner reads it without importing this
 * module. The runner empties it after a teardown. */
export function residue(): ResidueRecord[] {
  const g = globalThis as { __revlProcResidue?: ResidueRecord[] }
  g.__revlProcResidue ??= []
  return g.__revlProcResidue
}

export function residueLine(r: ResidueRecord): string {
  const what = r.leader === 'running'
    ? 'was still running at teardown'
    : 'had ended, and its process group was still running at teardown'
  const line = `child ${q(r.argv0)} (process group ${r.pgid}) ${what}; the group was killed`
  return r.noSidecar
    ? `${line}; this table kept no crash record (${r.noSidecar}), so \`revl recover --procs\` could not have found it`
    : line
}

/** End every child: TERM to each live group, a grace period, KILL. A group
 * with a live member is teardown residue: recorded, written to stderr, then
 * killed. Idempotent. */
export function closeTable(table: Table): void {
  if (table.closed) return
  table.closed = true
  let killed: ResidueRecord[] = []
  try {
    killed = call(table, { op: 'close' }, CLOSE_GRACE_MS * 3 + 5000) as ResidueRecord[]
  } finally {
    void table.worker.terminate()
    table.port.close()
  }
  for (const k of killed) {
    const why = k.noSidecar || table.noSidecar
    const r = why ? { ...k, noSidecar: why } : k
    const line = residueLine(r)
    residue().push({ ...r, line })
    process.stderr.write(`revl: residue: ${line}\n`)
  }
}

export function settled(): void {}

export function runArgv(table: Table, cmd: Cmd): Raw {
  if (table.closed) return refused('the process table is closed')
  const p = plan(table, cmd)
  if (typeof p === 'string') return refused(p)
  return toRaw(call(table, { op: 'run', plan: p }, p.timeoutMs + SLACK_MS) as Record<string, unknown>)
}

export function runAll(table: Table, cmds: Cmd[], atMost: bigint | number): Raw[] {
  if ((cmds ?? []).length === 0) return []
  if (table.closed) return cmds.map(() => refused('the process table is closed'))
  const plans = cmds.map((c) => plan(table, c))
  const width = Math.max(1, Math.min(Number(atMost) || 1, plans.length))
  // the worst case runs the longest bounds back to back on the narrowest lane
  const total = plans.reduce((s, p) => s + (typeof p === 'string' ? 0 : p.timeoutMs + SLACK_MS), 0)
  const got = call(table, { op: 'run_all', plans, atMost: width }, total + SLACK_MS) as Record<string, unknown>[]
  return got.map(toRaw)
}

export function start(table: Table, cmd: Cmd): Raw {
  if (table.closed) return refused('the process table is closed')
  const p = plan(table, cmd)
  if (typeof p === 'string') return refused(p)
  return toRaw(call(table, { op: 'start', plan: p }, SLACK_MS) as Record<string, unknown>)
}

export function signal(table: Table, child: bigint | number, sig: string): boolean {
  if (table.closed) return false
  return call(table, { op: 'signal', child: Number(child), sig: String(sig) }, SLACK_MS) as boolean
}

export function wait(table: Table, child: bigint | number, timeoutMs: bigint | number): Raw {
  if (table.closed) return refused('the process table is closed')
  const ms = Math.min(Math.max(0, Number(timeoutMs)), MAX_TIMEOUT_MS)
  return toRaw(call(table, { op: 'wait', child: Number(child), ms }, ms + SLACK_MS) as Record<string, unknown>)
}

export function readOut(table: Table, child: bigint | number, most: bigint | number): string {
  if (table.closed) return ''
  return call(table, { op: 'read_out', child: Number(child), most: Number(most) }, SLACK_MS) as string
}

/** How many processes this table forked (a test reads it to prove a refused
 * command forked nothing). */
export function spawnedCount(table: Table): number {
  return call(table, { op: 'spawned' }, SLACK_MS) as number
}

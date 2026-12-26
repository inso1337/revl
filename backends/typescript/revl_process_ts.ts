// Node-tier host for `stdlib/process.rvl` — start, identify, wait for and
// signal a long-running process. The peer of backends/python/revl_process.py:
// the same rules, the same refusal kinds ("spawn", "badarg", "gone", "reused",
// "denied") and the same sentences. Each extern is one `@ts ref` into this
// module.
//
// A revl call on this tier is synchronous. `start` and `wait` need an event
// loop (a spawn's pid and a child's exit code are only learned on one), so
// one lazily started worker thread owns every child: the main thread sends it
// an op and blocks on `Atomics.wait` until the answer arrives, bounded by the
// call's own budget. `identity`, `alive` and `signal` are plain synchronous
// calls on the main thread: /proc on Linux, `ps` + `sysctl kern.procargs2`
// elsewhere, and `process.kill` for signals (to `-pid` for a group).
//
// A start is an argv array with `shell: false` — never a shell line. The env
// object is the child's WHOLE environment (nothing is inherited). stdio is
// 'ignore': a started process is managed by pid, not by its pipes. `detached`
// puts the child in its own session and process group (pid == pgid), which is
// what makes a group signal reach the child and its children.

import * as fs from 'node:fs'
import * as path from 'node:path'
import { execFileSync } from 'node:child_process'
import { constants as osConstants } from 'node:os'
import { MessageChannel, type MessagePort, Worker, receiveMessageOnPort } from 'node:worker_threads'

/** `os.constants.signals` as a plain record. The @types/node `SignalConstants`
 * interface carries no index signature, so a string key cannot index it
 * directly (TS7053); a spread object literal can. */
const SIGNAL_NUMBERS: Record<string, number> = { ...osConstants.signals }

export interface Proc {
  pid: bigint | number
  start_ms: bigint | number
  argv: string[]
  detached: boolean
}

export interface Raw {
  ok: boolean
  kind: string
  why: string
  pid: bigint
  start_ms: bigint
  argv: string[]
  user: string
  detached: boolean
  done: boolean
  status: string
  code: bigint
  sent: boolean
}

const HAS_PROC = fs.existsSync('/proc')

// ------------------------------------------------------------------ identity

function bootTimeS(): number {
  try {
    for (const line of fs.readFileSync('/proc/stat', 'utf8').split('\n')) {
      if (line.startsWith('btime ')) return Number(line.split(/\s+/)[1])
    }
  } catch { /* no /proc/stat */ }
  return 0
}

const CLK_TCK = 100

function linuxIdentity(pid: number): { start_ms: number, argv: string[], user: string } | null {
  let stat: string
  try {
    stat = fs.readFileSync(`/proc/${pid}/stat`, 'utf8')
  } catch {
    return null
  }
  // comm may hold spaces and parens: the fields start after the last ')'
  const tail = stat.slice(stat.lastIndexOf(')') + 1).trim().split(/\s+/)
  // tail[0] is state; starttime is field 22 overall => tail index 19
  const starttime = Number(tail[19])
  if (!Number.isFinite(starttime)) return null
  const start_ms = Math.floor((bootTimeS() + starttime / CLK_TCK) * 1000)
  let argv: string[] = []
  try {
    const raw = fs.readFileSync(`/proc/${pid}/cmdline`)
    argv = raw.toString('utf8').split('\0').filter((p) => p !== '')
  } catch { /* zombie: argv unknown */ }
  let user = ''
  try {
    for (const line of fs.readFileSync(`/proc/${pid}/status`, 'utf8').split('\n')) {
      if (line.startsWith('Uid:')) {
        const uid = Number(line.split(/\s+/)[1])
        user = userOfUid(uid)
        break
      }
    }
  } catch { /* no status */ }
  return { start_ms, argv, user }
}

function userOfUid(uid: number): string {
  try {
    for (const line of fs.readFileSync('/etc/passwd', 'utf8').split('\n')) {
      const f = line.split(':')
      if (f.length >= 3 && Number(f[2]) === uid) return f[0]
    }
  } catch { /* no passwd */ }
  return String(uid)
}

const MONTHS: Record<string, number> = {
  Jan: 1, Feb: 2, Mar: 3, Apr: 4, May: 5, Jun: 6,
  Jul: 7, Aug: 8, Sep: 9, Oct: 10, Nov: 11, Dec: 12,
}

function psLstartMs(pid: number): number | null {
  // `ps -o lstart= -p PID` in the C-locale ctime form, parsed by hand
  try {
    const out = execFileSync('ps', ['-o', 'lstart=', '-p', String(pid)],
                             { encoding: 'utf8', timeout: 10000 }).trim()
    const parts = out.split(/\s+/)
    if (parts.length !== 5 || !(parts[1] in MONTHS)) return null
    const [hh, mm, ss] = parts[3].split(':').map(Number)
    const t = Date.UTC(Number(parts[4]), MONTHS[parts[1]] - 1, Number(parts[2]), hh, mm, ss)
    return Number.isFinite(t) ? t : null
  } catch {
    return null
  }
}

function psUser(pid: number): string {
  try {
    return execFileSync('ps', ['-o', 'user=', '-p', String(pid)],
                        { encoding: 'utf8', timeout: 10000 }).trim()
  } catch {
    return ''
  }
}

function macArgv(pid: number): string[] {
  // the exact argv from `sysctl kern.procargs2.<pid>` (NUL-separated)
  try {
    const raw = execFileSync('sysctl', ['-n', `kern.procargs2.${pid}`], { timeout: 10000 })
    return raw.toString('utf8').split('\0').filter((p) => p !== '')
  } catch { /* fall through to ps */ }
  try {
    const out = execFileSync('ps', ['-o', 'args=', '-p', String(pid)],
                             { encoding: 'utf8', timeout: 10000 }).trim()
    return out ? out.split(' ') : []
  } catch {
    return []
  }
}

/** (start_ms, argv, user) for a live pid, or null when there is none. A
 * zombie still answers (its start time tells a reused pid apart); its argv
 * may be empty, which the caller treats as "unknown". */
function readIdentity(pid: number): { start_ms: number, argv: string[], user: string } | null {
  if (HAS_PROC) return linuxIdentity(pid)
  const start_ms = psLstartMs(pid)
  if (start_ms === null) return null
  return { start_ms, argv: macArgv(pid), user: psUser(pid) }
}

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0)
    return true
  } catch (e) {
    return (e as NodeJS.ErrnoException).code === 'EPERM'
  }
}

// ------------------------------------------------------------------ the checks

function refused(kind: string, why: string): Raw {
  return { ok: false, kind, why, pid: 0n, start_ms: 0n, argv: [], user: '',
           detached: false, done: false, status: '', code: 0n, sent: false }
}

function okFull(extra: Partial<Raw>): Raw {
  return { ok: true, kind: '', why: '', pid: 0n, start_ms: 0n, argv: [], user: '',
           detached: false, done: false, status: '', code: 0n, sent: false,
           ...extra }
}

function programOf(argv0: string): string | null {
  if (argv0.includes('/')) return argv0
  for (const dir of (process.env.PATH ?? '/usr/bin:/bin').split(path.delimiter)) {
    if (dir === '') continue
    const candidate = path.join(dir, argv0)
    try {
      if (fs.statSync(candidate).isFile()) {
        fs.accessSync(candidate, fs.constants.X_OK)
        return candidate
      }
    } catch { /* not here */ }
  }
  return null
}

function envPairs(env: unknown): [string, string][] {
  if (env === undefined || env === null) return []
  if (env instanceof Map) return [...env.entries()].map(([k, v]) => [String(k), String(v)])
  return Object.entries(env as Record<string, unknown>).map(([k, v]) => [String(k), String(v)])
}

/** Validate one start; a string is the refusal kind+sentence pair. */
function plan(argv: string[], env: unknown, cwd: string, detached: boolean):
    { program: string, argv: string[], cwd: string | undefined, env: Record<string, string>, detached: boolean }
    | { kind: string, why: string } {
  argv = (argv ?? []).map(String)
  if (argv.length === 0 || argv[0] === '') {
    return { kind: 'badarg', why: 'argv is empty: name the program as argv[0]' }
  }
  if (argv.some((a) => a.includes('\0'))) {
    return { kind: 'badarg', why: 'an argv item holds a NUL byte' }
  }
  const clean: Record<string, string> = {}
  for (const [key, value] of envPairs(env)) {
    if (key === '' || key.includes('=') || key.includes('\0') || value.includes('\0')) {
      return { kind: 'badarg', why: `env key ${JSON.stringify(key)} is not a variable name` }
    }
    clean[key] = value
  }
  const program = programOf(argv[0])
  if (program === null) {
    return { kind: 'spawn', why: `argv[0] ${JSON.stringify(argv[0])} is not found on the PATH of the revl process` }
  }
  const cwdArg = String(cwd ?? '') || undefined   // undefined: revl's own cwd
  return { program, argv, cwd: cwdArg, env: clean, detached: Boolean(detached) }
}

function sameIdentity(recordedStartMs: number, recordedArgv: string[],
                      startMs: number, argv: string[]): boolean {
  // the start time is the discriminator; argv is compared too whenever the
  // OS still reports it (a zombie's argv reads empty and is not compared)
  if (Number(startMs) !== Number(recordedStartMs)) return false
  if (argv.length > 0 && argv.join('\0') !== recordedArgv.join('\0')) return false
  return true
}

function procFields(p: Proc): { pid: number, start_ms: number, argv: string[], detached: boolean } {
  return { pid: Number(p.pid), start_ms: Number(p.start_ms),
           argv: (p.argv ?? []).map(String), detached: Boolean(p.detached) }
}

/** Refuse a gone or reused pid; returns null when the handle still matches. */
function checkHandle(p: Proc): { kind: string, why: string } | null {
  const { pid, start_ms, argv } = procFields(p)
  if (!pidAlive(pid)) {
    return { kind: 'gone', why: `no process ${pid} is running` }
  }
  const got = readIdentity(pid)
  if (got === null) {
    return { kind: 'gone', why: `process ${pid} is running but its identity cannot be read` }
  }
  if (!sameIdentity(start_ms, argv, got.start_ms, got.argv)) {
    return { kind: 'reused', why: `pid ${pid} now belongs to a different process: its start time or command line no longer matches the record` }
  }
  return null
}

// ------------------------------------------------------------------ the worker

// CommonJS, evaluated in the worker thread. It owns every started child so
// the main thread can learn a pid and an exit code synchronously.
const WORKER = String.raw`
const { workerData, parentPort } = require('node:worker_threads')
const { spawn } = require('node:child_process')
const { counter, port } = workerData
const flag = new Int32Array(counter)
const children = new Map()   // pid -> { proc, exited, exit: {code, sig} | null }

function answer(seq, reply) {
  port.postMessage({ seq, reply })
  Atomics.add(flag, 0, 1)
  Atomics.notify(flag, 0)
}

function launch(p) {
  return new Promise((resolve) => {
    let proc
    try {
      proc = spawn(p.program, p.argv.slice(1), {
        argv0: p.argv[0], cwd: p.cwd, env: p.env, detached: p.detached,
        shell: false, stdio: 'ignore',
      })
    } catch (e) {
      resolve({ kind: 'spawn', why: 'could not start ' + JSON.stringify(p.argv[0]) + ': ' + (e.code || e.message) })
      return
    }
    proc.once('error', (e) => {
      if (proc.pid === undefined) {
        resolve({ kind: 'spawn', why: 'could not start ' + JSON.stringify(p.argv[0]) + ': ' + (e.code || e.message) })
      }
    })
    proc.once('spawn', () => {
      const c = { proc, exited: null, exit: null }
      c.exited = new Promise((done) => proc.once('exit', (code, sig) => {
        c.exit = { code, sig }
        done()
      }))
      children.set(proc.pid, c)
      resolve({ pid: proc.pid })
    })
  })
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms))

async function handle(m) {
  switch (m.op) {
    case 'start': {
      const got = await launch(m.plan)
      return got
    }
    case 'wait': {
      const c = children.get(m.pid)
      if (!c) return { missing: true }
      if (c.exit === null) await Promise.race([c.exited, sleep(Math.max(0, m.ms))])
      if (c.exit === null) return { done: false }
      return { done: true, code: c.exit.code, sig: c.exit.sig }
    }
  }
  return null
}

parentPort.on('message', async (m) => {
  let reply
  try { reply = await handle(m) } catch (e) { reply = { thrown: String(e && e.stack || e) } }
  answer(m.seq, reply)
})
answer(0, 'ready')
`

interface ProcWorker {
  worker: Worker
  port: MessagePort
  counter: Int32Array
  seq: number
}

let _worker: ProcWorker | null = null

function worker(): ProcWorker {
  if (_worker !== null) return _worker
  const counter = new Int32Array(new SharedArrayBuffer(4))
  const { port1, port2 } = new MessageChannel()
  const w = new Worker(WORKER, {
    eval: true,
    // the worker's code is CommonJS whatever flags the parent runs under
    execArgv: [],
    workerData: { counter: counter.buffer, port: port2 },
    transferList: [port2],
  })
  w.unref()
  const pw: ProcWorker = { worker: w, port: port1, counter, seq: 0 }
  _worker = pw
  answered(pw, 0, 0, 'open', SLACK_MS)   // a worker that cannot start fails here, by name
  return pw
}

// Slack past a call's own budget for the worker to answer.
const SLACK_MS = 5000

// A shared cell to sleep on synchronously in the unregistered-wait poll.
const SLEEPER = new Int32Array(new SharedArrayBuffer(4))

function call(message: Record<string, unknown>, budgetMs: number): unknown {
  const pw = worker()
  const seq = ++pw.seq
  const seen = Atomics.load(pw.counter, 0)
  pw.worker.postMessage({ ...message, seq })
  return answered(pw, seq, seen, String(message.op), budgetMs)
}

function answered(pw: ProcWorker, seq: number, seen: number, op: string, budgetMs: number): unknown {
  const deadline = Date.now() + budgetMs
  for (;;) {
    for (let got = receiveMessageOnPort(pw.port); got; got = receiveMessageOnPort(pw.port)) {
      const m = got.message as { seq: number, reply: unknown }
      if (m.seq !== seq) continue
      const reply = m.reply as { thrown?: string } | null
      if (reply && typeof reply === 'object' && 'thrown' in reply) {
        throw new Error(`the process host failed: ${reply.thrown}`)
      }
      return m.reply
    }
    const left = deadline - Date.now()
    if (left <= 0) throw new Error(`the process host did not answer \`${op}\` in ${budgetMs} ms`)
    Atomics.wait(pw.counter, 0, seen, left)
    seen = Atomics.load(pw.counter, 0)
  }
}

// ------------------------------------------------------------------ the externs

// pids this runtime started (the worker holds their ChildProcess objects).
const _started = new Set<number>()

/** Start one process; the handle carries the pid and the identity read back
 * from the OS right after the fork. */
export function start(argv: string[], env: unknown, cwd: string, detached: boolean): Raw {
  const p = plan(argv, env, cwd, detached)
  if ('kind' in p) return refused(p.kind, p.why)
  const got = call({ op: 'start', plan: p }, SLACK_MS) as
    { kind?: string, why?: string, pid?: number }
  if (got.kind !== undefined) return refused(got.kind, String(got.why ?? ''))
  const pid = Number(got.pid)
  _started.add(pid)
  const ident = readIdentity(pid)
  const start_ms = ident !== null ? ident.start_ms : Date.now()
  return okFull({ pid: BigInt(pid), start_ms: BigInt(start_ms),
                  argv: p.argv, detached: p.detached })
}

/** The process's pid, start time (epoch ms), argv and user — kind "gone"
 * when no such process is running. */
export function identity(pid: bigint | number): Raw {
  const p = Number(pid)
  const got = readIdentity(p)
  if (got === null && !pidAlive(p)) return refused('gone', `no process ${p} is running`)
  if (got === null) {
    return refused('gone', `process ${p} is running but its identity cannot be read`)
  }
  return okFull({ pid: BigInt(p), start_ms: BigInt(got.start_ms),
                  argv: got.argv, user: got.user })
}

/** Whether the handle's pid is still that same process. */
export function alive(p: Proc): boolean {
  return checkHandle(p) === null && pidAlive(procFields(p).pid)
}

/** Wait at most `timeout_ms` for a started process to end. `done` false:
 * still running at the bound. Only a process this runtime started has a
 * knowable exit status. */
export function wait(p: Proc, timeoutMs: bigint | number): Raw {
  const { pid } = procFields(p)
  // ours: the worker holds the child, so its exit status is knowable whether
  // or not it has ended already — no OS identity check needed
  if (!_started.has(pid)) {
    const bad = checkHandle(p)
    if (bad !== null) return refused(bad.kind, bad.why)
  }
  const ms = Math.max(0, Number(timeoutMs))
  const got = call({ op: 'wait', pid, ms }, ms + SLACK_MS) as
    { missing?: boolean, done?: boolean, code?: number | null, sig?: string | null }
  if (got.missing) {
    // not started by this runtime: poll liveness; if it ends during the
    // bound we cannot know how, and say so rather than invent a status
    const deadline = Date.now() + ms
    for (;;) {
      if (!pidAlive(pid)) {
        return refused('gone', `process ${pid} ended and was not started by this runtime, so its exit status is unknown`)
      }
      if (Date.now() >= deadline) return okFull({ pid: BigInt(pid), done: false })
      Atomics.wait(SLEEPER, 0, 0, Math.min(10, deadline - Date.now()))
    }
  }
  if (!got.done) return okFull({ pid: BigInt(pid), done: false })
  if (got.sig) {
    return okFull({ pid: BigInt(pid), done: true, status: 'signaled',
                    code: BigInt(SIGNAL_NUMBERS[got.sig] ?? 0) })
  }
  return okFull({ pid: BigInt(pid), done: true, status: 'exited',
                  code: BigInt(got.code ?? 0) })
}

/** Send `sig` to the handle's process — or its whole group when `group` is
 * true and the child is a group leader. A reused pid is refused. */
export function signal(p: Proc, sig: string, group: boolean): Raw {
  const bad = checkHandle(p)
  if (bad !== null) return refused(bad.kind, bad.why)
  const { pid, detached } = procFields(p)
  const name = { Term: 'SIGTERM', Kill: 'SIGKILL', Int: 'SIGINT',
                 Hup: 'SIGHUP', Stop: 'SIGSTOP', Cont: 'SIGCONT' }[String(sig)]
  if (name === undefined) return refused('badarg', `unknown signal ${JSON.stringify(String(sig))}`)
  if (group && !detached) {
    return refused('badarg', `pid ${pid} is not a process-group leader: start it detached to signal its group`)
  }
  try {
    process.kill(group ? -pid : pid, name)
    return okFull({ pid: BigInt(pid), sent: true })
  } catch (e) {
    const code = (e as NodeJS.ErrnoException).code
    if (code === 'ESRCH') return okFull({ pid: BigInt(pid), sent: false })
    if (code === 'EPERM') return refused('denied', `not permitted to signal pid ${pid}`)
    return refused('gone', `no process ${pid} is running`)
  }
}

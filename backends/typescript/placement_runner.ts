// One node-placed process of a placement composition (spawned by
// src/revl/placement.py for a process whose backend is "node").
//
// Same spec shape as src/revl/_process_runner.py, plus `module`: the path to
// the emitted cordis-ts module for this composition. Brings its slice up on a
// cordis Context: load cross-consumed keys as bridge proxies, load its own
// components (emitted TS), serve the keys other processes need, run probes,
// hold until SIGTERM, then tear down consumers-first.
//
// Output is line-prefixed `[name]` so the conductor can interleave processes.

import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

import { Context } from 'cordis'

import { argumentName, decodeAs, encodeAs, makeProxy, parseWire, serve, signatureOf } from './bridge.ts'
import { assertNoResidue, fiberStateName, plug, realmLabel, redactText, snapshotRuntime } from './runtime.ts'

// The uncaught-failure funnel (issue #814, the ts half of the same rule the py
// driver, the java runners and the go runner follow).
//
// `log()` funnels every line this process prints (item 815) and the bridge
// funnels the reply it sends back across a seam, but the failures those two
// expect are not the only ones a boot can raise: a ref hash check, a config
// hook, a serve setup, an inverse during teardown — anything the load path and
// the probe path do not catch — used to escape as an UNCAUGHT EXCEPTION, and
// node prints that itself: the error, its message and the full stack, straight
// to stderr, unfunnelled. The conductor merges that verbatim
// (`placement.py::pump` spawns children with `stderr=subprocess.STDOUT`), and a
// message and a stack quote whatever the failing frame held. This module is
// top-level-await, so a rejected top-level await arrives here too.
//
// One redacted line, non-zero exit: still loud, still machine-visible, no
// longer an unanalysed crossing. Exiting rather than rethrowing keeps the
// process from unwinding into a teardown that would print `DOWN` — the
// conductor's clean-teardown signal, which a process that died mid-boot must
// not claim (E7).
//
// `fs.writeSync` and not `console.log`: the process is about to exit, and a
// line still sitting in a piped stream's buffer when `process.exit` runs is
// dropped — a funnel that prints nothing is not a funnel. (The java tier's
// `System.err.flush()` before `Runtime.halt` is the same precaution.)
//
// The label is hoisted and defaulted so a boot that fails before the spec names
// this process — an unreadable spec, a spec without `name` — still prints one.
// It has to be the `name` the rest of the runner uses, and it has to be
// initialized before the handlers are installed: a handler that ran while it
// was still in its temporal dead zone would throw instead of reporting.
let name = 'proc'

function fatal(reason: unknown): void {
  const detail = reason instanceof Error ? `${reason.name}: ${reason.message}` : String(reason)
  fs.writeSync(2, `[${name}] FATAL ${redactText(detail)}\n`)
  process.exit(1)
}

// Installed unconditionally, and before anything that can fail. An
// `unhandledRejection` is included because node's default disposition for one
// is to raise it as an uncaught exception anyway: leaving it to the default
// would leave exactly the channel this closes open, one event-loop turn later.
process.on('uncaughtException', fatal)
process.on('unhandledRejection', fatal)

// The spec carries the host's config values as JSON text, and plain
// JSON.parse rounds an integer literal past 2^53 to a double — an `Int`
// config field then boots with a different value than the py tier keeps
// exact (the same loss issue #1566 closed on the seam wire). parseWire reads
// the text keeping every integer literal exact — past 2^53 as a `bigint`,
// which is what this tier's `Int` is — and reads the non-finite Float words
// py's json.dumps writes, which JSON.parse refuses outright.
function readSpec(specPath: string): any {
  try {
    return parseWire(fs.readFileSync(specPath, 'utf8'))
  } catch {
    fatal(`the spec file ${specPath} is not readable JSON`)
  }
}

const spec = readSpec(process.argv[2])
name = spec.name ?? 'proc'

// issue #1621: the `--once` runner hands this process a per-run token as the
// first line of stdin, and the four proof lines (UP, NO-RESIDUE, RESIDUE-LEFT,
// DOWN) carry it, so a program's own output cannot forge them. Read here,
// before the composition module is imported (so before any host code runs),
// into a binding of this module that the emitted module cannot import. The
// spec carries only the flag: it is a file the program could read.
function readProofToken(): string {
  const bytes: number[] = []
  const one = Buffer.alloc(1)
  for (;;) {
    let n = 0
    try {
      n = fs.readSync(0, one, 0, 1, null)
    } catch (error: any) {
      if (error?.code === 'EAGAIN') continue
      break
    }
    if (n === 0 || one[0] === 0x0a) break
    bytes.push(one[0])
  }
  return Buffer.from(bytes).toString('utf8').trim()
}
const proofName: string = spec.proofOnStdin === true
  ? `${name}#${readProofToken()}`
  : name

// item 396 option B: a `@ts ref` thunk resolves its host module at call time
// through `globalThis.__REVL_REF_ROOT__` joined with the recorded relative path
// (so the emitted artifact carries no machine path). Set it BEFORE the module is
// imported, and HASH-CHECK each ref's file against the IR pin before any host
// code can run — the ts twin of the py driver's plug-time refusal.
;(globalThis as any).__REVL_REF_ROOT__ = spec.refRoot ?? ''
// item 410: the SECOND root a stdlib-origin `@ts ref` resolves against — the
// install tree. The runner LIVES at backends/typescript/placement_runner.ts, and
// in both supported layouts (source checkout, installed wheel) the install root
// is exactly two directories up, so we self-derive it when the spec omits the
// key. This makes multi-process placement work without threading the stdlib root
// through placement.py's spec, and never falls back to the user root.
const _stdlibRefRoot: string =
  spec.stdlibRefRoot ?? path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..', '..')
;(globalThis as any).__REVL_STDLIB_REF_ROOT__ = _stdlibRefRoot

// Stream-based sha256 helper: avoids slurping large files into memory.
async function sha256File(abs: string): Promise<string> {
  return await new Promise((resolve, reject) => {
    const hash = crypto.createHash('sha256')
    const rs = fs.createReadStream(abs)
    rs.on('error', reject)
    hash.on('error', reject)
    rs.on('data', (chunk) => hash.update(chunk))
    rs.on('end', () => resolve(hash.digest('hex')))
  })
}
for (const ref of (spec.refs || []) as Array<{ extern: string; path: string; sha256: string; root?: string }>) {
  // per-kind: a stdlib ref hash-checks against the install root, a user ref
  // against the user root. No cross-domain fallback — the two roots are the two
  // trust domains (item 410 invariants 1 and 2).
  const base = ref.root === 'stdlib' ? _stdlibRefRoot : (spec.refRoot ?? '')
  const abs = path.resolve(base, ref.path)
  let got: string
  try {
    got = await sha256File(abs)
  } catch (e) {
    throw new Error(`revl @ts ref for extern \`${ref.extern}\`: cannot read ${abs} (${e})`)
  }
  if (got !== ref.sha256)
    throw new Error(
      `revl @ts host-module ref for extern \`${ref.extern}\` does not match the ` +
      `file pinned at compile: expected sha256 ${ref.sha256} for ${ref.path}, ` +
      `but ${abs} hashes ${got} (item 396 option B / 410 deploy contract)`,
    )
}

function log(channel: string, subject: string, detail = ''): void {
  // item 815: the runner owns the `load` / `serve` / `proxy` / `probe` channels
  // outright — only the `host` trace funnels through `runtime._record` — so
  // every line this process prints is a sink. Scrub both halves against the
  // process-wide registry, the ts twin of `PlacementRunner.redactSecrets`.
  // Without it a probe whose provider raised locally printed the credential
  // verbatim while the py and java runners scrubbed the same line.
  console.log(
    `[${name}] ${channel.padEnd(6)}| ${redactText(String(subject)).padEnd(16)}| `
    + `${redactText(detail)}`.trimEnd(),
  )
}

// --- probes: parsed, not evaluated -----------------------------------------
// A placement file is *data*, not a program, so a probe is dispatched from a
// parse rather than handed to `new Function` (the JS `eval`). The admitted
// grammar is the same one every other backend requires (src/revl/placement.py
// ::_parse_probe, src/revl/_process_runner.py::_eval_probe): one method call
// on one key this process holds, with literal arguments.

const PROBE_RE = /^\s*([A-Za-z_$][\w$]*)\.([A-Za-z_$][\w$]*)\(([\s\S]*)\)\s*$/

/** Scan a probe's argument list: string / number / true / false / null only. */
function parseProbeArgs(src: string): unknown[] {
  const args: unknown[] = []
  let rest = src.trim()
  while (rest.length > 0) {
    if (rest[0] === "'" || rest[0] === '"') {
      const quote = rest[0]
      let i = 1
      let text = ''
      for (; i < rest.length && rest[i] !== quote; i++) {
        if (rest[i] === '\\' && i + 1 < rest.length) i++
        text += rest[i]
      }
      if (i >= rest.length) throw new Error(`unterminated string literal in probe args: ${src}`)
      args.push(text)
      rest = rest.slice(i + 1).trim()
      if (rest.length > 0 && rest[0] !== ',') {
        throw new Error(`probe arguments must be a comma-separated literal list: ${src}`)
      }
    } else {
      const end = rest.indexOf(',')
      const raw = (end < 0 ? rest : rest.slice(0, end)).trim()
      if (raw === 'true' || raw === 'false') args.push(raw === 'true')
      else if (raw === 'null') args.push(null)
      // an integer literal past 2^53 stays exact as a `bigint` (issue #1566)
      else if (/^-?\d+$/.test(raw) && !Number.isSafeInteger(Number(raw))) args.push(BigInt(raw))
      else if (raw !== '' && !Number.isNaN(Number(raw))) args.push(Number(raw))
      else throw new Error(`probe arguments must be literals, got ${JSON.stringify(raw)}`)
      rest = end < 0 ? '' : rest.slice(end + 1).trim()
    }
    if (rest.startsWith(',')) rest = rest.slice(1).trim()
  }
  return args
}

/** Run one probe; the text of its answer, coded as a seam reply is. */
async function evalProbe(expr: string, scope: Record<string, unknown>): Promise<string> {
  const match = PROBE_RE.exec(expr)
  if (!match) throw new Error('probe must be of the form key.method(arg, ...)')
  const [, key, method, argSrc] = match
  if (!(key in scope)) {
    const held = Object.keys(scope).sort().join(', ') || 'none'
    throw new Error(`'${key}' is not a key this process holds (holds: ${held})`)
  }
  const service = scope[key] as Record<string, unknown>
  const target = service?.[method]
  if (typeof target !== 'function') throw new Error(`'${key}' has no method '${method}'`)
  // issue #1566: a probe's literals are decoded by the method's declared
  // types, as a seam argument is, so `s.bump(41)` hands the method `41n`.
  const sig = signatureOf(typing, key, method)
  const call = `${key}.${method}`
  const args = parseProbeArgs(argSrc).map((a, i) =>
    (sig ? decodeAs(a, sig.params[i], typing?.types, argumentName(sig, i, call)) : a))
  const value = await target.apply(service, args)
  if (value === undefined) return 'undefined'
  return encodeAs(value, sig?.returns, typing?.types, `the reply of ${call}`, 'print')
}

// issue #1566: the declared seam types (`placement.py` `seam_typing`); absent
// in a spec from an older conductor, which then decodes as before.
const typing = spec.typing ?? null

const mod = await import(pathToFileURL(path.resolve(spec.module)).href)

// item 256 / issue #1936: resolve each bound secret once at plug, from
// `REVL_SECRET_<NAME>` (NAME upper-cased), and install it into the module's
// `_REVL_SECRETS` before any component loads, as the py driver does
// (src/revl/run.py `_resolve_secrets`). The value comes from this process's
// environment, never from the spec file, and is never logged. A declared
// secret with no value refuses the plug, naming the variable but never a value.
// A module that binds no secret exports no `_REVL_SECRET_NAMES`.
for (const name of (mod._REVL_SECRET_NAMES ?? []) as string[]) {
  const envKey = 'REVL_SECRET_' + name.toUpperCase()
  const value = process.env[envKey]
  if (value === undefined) {
    throw new Error(
      `capability-bound secret \`${name}\` has no value at plug: set the ` +
        `environment variable \`${envKey}\` (or supply it through the driver's ` +
        'secret source). There is no default for a secret (item 256).',
    )
  }
  mod._REVL_SECRETS[name] = value
}
const ctx = new Context()
// issue #4128: every fiber that settled FAILED, a spawned one included (cordis
// keeps its spawner ACTIVE), in transition order.
const failedFibers: string[] = []
ctx.on('internal/status', (fiber: any, oldState: number) => {
  const state = fiberStateName(fiber.state)
  log('fiber', fiber.name, `${fiberStateName(oldState)} -> ${state}`)
  if (state === 'FAILED' && !failedFibers.includes(fiber.name)) failedFibers.push(fiber.name)
})

// once mode: `revl run --backend ts --once` drives the boot -> LIFO teardown
// -> no-residue proof round-trip and exits; a placement spec never sets this,
// so the hold-until-stopped behavior below is unchanged for placements.
const once: boolean = spec.once === true
// the no-residue proof is a diff against the pre-load runtime: registry,
// reflect, root effects, event hooks, and host resources (runtime.ts R4).
const baseline = snapshotRuntime(ctx)

const fibers: Array<[string, any]> = []

// 1. proxies for keys provided by other processes. A seam is local (a UDS
//    `socket`) or a network TCP+mTLS `endpoint` (item 56/149): the node client
//    dials both. `deadline` (seconds; src/revl/placement.py) bounds each call —
//    a wedged provider breaches a SeamDeadline rather than blocking the consumer.
for (const [key, info] of Object.entries<any>(spec.proxies || {})) {
  const target = info.endpoint ?? info.socket
  const deadlineMs = info.deadline != null ? info.deadline * 1000 : null
  // item 118: the correlation envelope this consumer stamps on every crossing,
  // when placement.py shipped one for this seam (its own peer identity + the
  // composition, plus a per-boot secret on a LOCAL seam; a network seam carries
  // no secret because the mTLS handshake already bound the identity). Absent,
  // the request line is byte-identical to the pre-118 wire.
  const { component, onPeerLost } = makeProxy(
    key, info.methods, target, deadlineMs, info.correlation ?? null, typing,
  )
  const fiber = ctx.plugin(component)
  await fiber
  fibers.push([`${key}-proxy`, fiber])
  onPeerLost(() => void fiber.dispose())
  const where = info.endpoint ? `tcp://${info.endpoint.host}:${info.endpoint.port}` : info.socket
  log('proxy', key, `-> ${where}`)
}

// 2. this process's own components, in IR load order.
//
// A faulting activation (a `fail` step, or the fault sweep's injected one)
// rejects the fiber's promise. The emitted apply() has already unwound its own
// effects and run its frame's Phase-2 compensations by then. Record the load
// error and go on to the LIFO teardown and the no-residue proof, as the go,
// java and rust runners do; letting the rejection escape made it FATAL, so the
// ts tier could not drive a faulting activation at all and the cross-tier
// sweep skipped it.
for (const cname of spec.components as string[]) {
  // issue #4017: an `Int` is a `bigint` on this tier. parseWire reads the
  // spec exact past 2^53 (#4337) but still reads a small integer as a
  // `number`, where an in-body `Int` literal is a `bigint` — so the spec
  // lists where each `Int` sits (field, then list indices and map/record
  // keys) with its exact decimal text, and each is rebuilt by the declared
  // type.
  const config = (spec.config || {})[cname]
  for (const [path, text] of ((spec.intConfig || {})[cname] || []) as [(string | number)[], string][]) {
    let at: any = config
    for (const step of path.slice(0, -1)) at = at[step]
    at[path[path.length - 1]] = BigInt(text)
  }
  // issue #2252: a component the bundle does not export is a FATAL spec/build
  // mismatch, as in the rust (#2200) and go runners. `plug` on `undefined`
  // died on a TypeError that named nothing and left the components already
  // booted undisposed. The FATAL line goes FIRST, so a dispose that never
  // settles, or one that raises an unhandled rejection, cannot hide which
  // component is missing. Then dispose what did boot, last first, bounded to
  // the teardown bound in all; a dispose not seen to settle says so rather than claiming it
  // ran. `process.exit`, not `teardown`, so no `DOWN` is claimed. The lines are
  // written synchronously: a piped stdout is async and `exit` would drop them.
  if (mod[cname] === undefined) {
    fs.writeSync(
      2,
      `[${name}] FATAL ${redactText(
        `unknown component ${cname}: the spec names a component this build does not have`,
      )}\n`,
    )
    const syncLog = (subject: string, detail: string): void => {
      fs.writeSync(
        1,
        `[${name}] ${'swap'.padEnd(6)}| ${redactText(subject).padEnd(16)}| ${redactText(detail)}`.trimEnd() + '\n',
      )
    }
    // Left ref'd on purpose: an unref'd timer lets the loop drain on a dispose
    // that never settles, and node then exits 13 with its own unredacted
    // warning. `process.exit(1)` below ends the process anyway.
    const timeout = new Promise<'timeout'>((resolve) => {
      setTimeout(() => resolve('timeout'), teardownGraceMs())
    })
    for (const [label, booted] of [...fibers].reverse()) {
      let confirmed = false
      try {
        const outcome = await Promise.race([
          Promise.resolve(booted.dispose()).then(() => 'done' as const),
          timeout,
        ])
        confirmed = outcome === 'done'
      } catch (error) {
        syncLog(label, `dispose NOT confirmed: ${error instanceof Error ? error.message : String(error)}`)
        continue
      }
      syncLog(label, confirmed ? 'dispose' : 'dispose NOT confirmed: timed out')
    }
    process.exit(1)
  }
  // issue #1567: `plug` applies the component's `isolate` placements before
  // plugging. `ctx.plugin` dropped them, so an isolated provision landed in
  // the shared realm and two tenants of one key collided in one process.
  const fiber = config ? plug(ctx, mod[cname], config) : plug(ctx, mod[cname])
  try {
    await fiber
  } catch (error) {
    const detail = error instanceof Error ? error.message : String(error)
    log('load', cname, `load error: ${detail}`)
  }
  fibers.push([cname, fiber])
  log('load', cname, `state=${fiberStateName(fiber.state)}`)
}

// Issue #1567: a served or probed key resolves in the py tier's `resolve_key`
// order, off the spec's `placements` (key -> this process's provisions of it,
// each with the realm an `isolate` publishes it in): the shared realm when the
// key is provided there, or when this process does not provide it (a proxy);
// else its one isolated realm, read strictly; a key isolated in two or more
// realms is refused naming each provider and realm.
const placements: Record<string, Array<{ component: string; realm: string | null }>> =
  spec.placements || {}
function resolveKey(key: string): unknown {
  const at = placements[key] || []
  if (at.length === 0 || at.some((p) => p.realm == null)) return (ctx as any)[key]
  if (at.length === 1) {
    // labels are per (realm, key) since issue #1543, as `plug` mints them
    return (ctx as any).isolate(key, realmLabel(at[0].realm as string, key)).reflect.get(key)
  }
  const where = at.map((p) => `\`${p.component}\` in realm \`${p.realm}\``).join(', ')
  throw new Error(
    `key '${key}' is provided in ${at.length} realms (${where}); a call names a key, ` +
      `not a realm, so it has no single provider to reach`,
  )
}
// `serve` and the probe scope index their context by key; this view answers
// each index through `resolveKey`.
const resolved = new Proxy({}, { get: (_target, key) => resolveKey(String(key)) }) as any

// 3. serve keys other processes need
let server: import('node:net').Server | undefined
if (spec.serve) {
  // `methods` (key -> declared operations) is the stub's allowlist; fall back
  // to the bare key list for a spec written before it existed.
  server = await serve(resolved, spec.serve.methods ?? spec.serve.keys, spec.serve.socket, typing)
  log('serve', spec.serve.keys.join(', '), `-> ${spec.serve.socket}`)
}

// 4. probes: call provided services (may cross a seam), print results
const scope: Record<string, unknown> = {}
for (const key of (spec.provides || []) as string[]) {
  Object.defineProperty(scope, key, { enumerable: true, get: () => resolved[key] })
}
for (const key of Object.keys(spec.proxies || {})) scope[key] = (ctx as any)[key]
for (const expr of (spec.probe || []) as string[]) {
  try {
    log('probe', expr, `=> ${await evalProbe(expr, scope)}`)
  } catch (error) {
    log('probe', expr, `ERROR ${error}`)
  }
}

// 5. teardown, consumers first (reverse load order — the same contract the py
//    driver's _dispose_all and the rust runner's teardown enforce). In once
//    mode the runner then proves no residue against the pre-load snapshot and
//    exits; otherwise it holds until the conductor stops us.
//
// DEFINED, AND ITS HANDLERS INSTALLED, BEFORE THE `UP` LINE IS PRINTED — see
// the block above the print below for why the order is the contract.
let stopping = false

// The bound on the whole teardown, in ms, shared by every fiber's dispose as
// the go runner shares one context. It is the conductor's grace
// (`REVL_TEARDOWN_GRACE`, a positive number of seconds, clamped to a day;
// anything else is the conductor's default) less a margin, so the runner's
// FATAL line is written before the conductor's kill can swallow it. The
// default is `_TEARDOWN_GRACE` in `src/revl/placement.py`, the single source:
// a runner that defaulted lower called a correct 5 to 30 second inverse a
// failed teardown (issue #2356). The margin never exceeds half the grace,
// which keeps a short grace usable.
// The constants live inside the function: it is called from the boot-failure
// path above, before a module-level `const` here would have been initialised.
function teardownGraceMs(raw: string | undefined = process.env.REVL_TEARDOWN_GRACE): number {
  const DEFAULT_TEARDOWN_GRACE_S = 30
  const TEARDOWN_MARGIN_S = 2
  // the most a grace may ask for (`_TEARDOWN_GRACE_MAX`); more is clamped
  const MAX_TEARDOWN_GRACE_S = 86400
  const parsed = raw === undefined ? NaN : Number(raw)
  const grace = parsed > 0
    ? Math.min(parsed, MAX_TEARDOWN_GRACE_S)
    : DEFAULT_TEARDOWN_GRACE_S
  return (grace - Math.min(TEARDOWN_MARGIN_S, grace / 2)) * 1000
}

// `log`, written synchronously and through the same scrub: the unconfirmed
// path ends in `process.exit(1)`, and a piped stdout is async, so a plain
// `console.log` line could be dropped by that exit.
function logNow(channel: string, subject: string, detail: string): void {
  fs.writeSync(
    1,
    `[${name}] ${channel.padEnd(6)}| ${redactText(String(subject)).padEnd(16)}| `
      + `${redactText(detail)}`.trimEnd() + '\n',
  )
}

async function teardown(): Promise<void> {
  if (stopping) return
  stopping = true
  // A dispose that rejects, or does not settle before the shared deadline, is
  // not confirmed: the unwind did not finish, so the run claims neither a
  // residue verdict nor `DOWN` (issue #2339). The timer is left ref'd until
  // the loop ends: an unref'd one lets the loop drain on a dispose that never
  // settles, and node then exits 13 with its own unredacted warning.
  let timer: ReturnType<typeof setTimeout> | undefined
  const deadline = new Promise<'timeout'>((resolve) => {
    timer = setTimeout(() => resolve('timeout'), teardownGraceMs())
  })
  const unconfirmed: string[] = []
  for (const [label, fiber] of [...fibers].reverse()) {
    let reason: string | undefined
    try {
      const outcome = await Promise.race([
        Promise.resolve(fiber.dispose()).then(() => 'done' as const),
        deadline,
      ])
      if (outcome !== 'done') reason = 'timed out'
    } catch (error) {
      reason = error instanceof Error ? error.message : String(error)
    }
    if (reason === undefined) {
      logNow('swap', label, 'dispose')
    } else {
      logNow('swap', label, `dispose NOT confirmed: ${reason}`)
      unconfirmed.push(label)
    }
  }
  clearTimeout(timer)
  if (server) server.close()
  if (unconfirmed.length > 0) {
    fatal(
      'teardown incomplete: dispose not confirmed for ' +
        unconfirmed.join(', '),
    )
  }
  if (once) {
    // no-residue proof (the cordis-ts mirror of the rust runner's once mode:
    // registry().len()==0 / reflect().services().len()==0, and of the py
    // driver's registry.size==0 / reflect.store=={} check): after a LIFO
    // teardown the live runtime must match its pre-load snapshot — nothing
    // left in the registry, nothing in reflect, no effects/hooks/resources.
    const now = snapshotRuntime(ctx)
    log('residue', 'registry', `${now.registrySize} live plugin(s)`)
    log('residue', 'provisions', `${now.serviceImpls.length} service(s) provided`)
    // issue #3511: a child process group `stdlib/shell.rvl`'s table had to
    // kill at its close is residue; the close killed it, this names it.
    const children = ((globalThis as { __revlProcResidue?: { line?: string }[] })
      .__revlProcResidue ?? []).splice(0)
    for (const child of children) log('residue', 'children', child.line ?? 'a child group was killed')
    try {
      assertNoResidue(ctx, baseline)
      if (children.length > 0) throw new Error(`${children.length} child process group(s) killed at teardown`)
      console.log(`[${proofName}] NO-RESIDUE — the composition left nothing behind`)
    } catch (error) {
      console.log(`[${proofName}] RESIDUE-LEFT — ${String(error).split('\n')[0]}`)
    }
  }
  console.log(`[${proofName}] DOWN`)
  process.exit(0)
}

// THE HANDLERS GO UP BEFORE THE `UP` LINE, and that ordering is the whole
// contract (the ts half of the fix py got in #226; issue 290). `[${name}] UP`
// is what the conductor waits on: `run_placement`'s `--once` path blocks on
// every child's UP and then calls `stop_all` immediately, so the SIGTERM can
// land microseconds after the print. Printing first left a window in which
// node's DEFAULT SIGTERM disposition was still in force, and a signal arriving
// inside it killed this process outright — no LIFO unwind, no inverses
// replayed, no residue proof, no `DOWN` (G7 and R4, both violated).
//
// The window belongs to the LAST process to boot — every earlier one is still
// being waited on — which is why it lands on the process most likely to still
// owe an inverse and a residue proof.
//
// They are installed unconditionally, once mode included: `teardown` is
// idempotent (the `stopping` guard), so a signal arriving while the once-mode
// teardown is already running is absorbed rather than turned back into a kill.
// Note `teardown` closes over `stopping`, which is why the whole definition —
// not just the two `process.on` calls — had to move above the print: reading
// `stopping` from a handler installed while that `let` was still in its
// temporal dead zone would throw instead of tearing down.
process.on('SIGTERM', teardown)
process.on('SIGINT', teardown)

// issue #4128: the `--once` driver fails the run on a FAILED component and names
// the ones left PENDING behind it, so it is told the states before teardown.
if (once && spec.proofOnStdin === true) {
  const pending = fibers
    .filter(([, fiber]) => fiberStateName(fiber.state) === 'PENDING').map(([label]) => label)
  console.log(`[${proofName}] COMPONENTS ${JSON.stringify({ failed: failedFibers, pending })}`)
}
console.log(`[${proofName}] UP`)

if (once) {
  await teardown()
} else {
  const keepAlive = setInterval(() => {}, 1 << 30) // hold the event loop
  void keepAlive
}

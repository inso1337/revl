// py<->node interop bridge, consumer (Node / cordis) side.
//
// Mirror of backends/python/bridge.py's proxy half: a cordis component that
// provides a key by forwarding calls to a Unix-socket stub running in another
// process (here, the Python provider from demo/bridge_pypy.py). To the
// consumer, `ctx.db` is an ordinary provider; the language boundary is invisible.
//
// The crossed method here, Database.execute, is SYNCHRONOUS, which `revl audit`
// classifies as address-space-bound: a sync call over a socket is chatty. We
// honor that literally. Each call is a blocking round-trip (execFileSync a
// one-shot client), so the demo pays exactly the cost the audit predicts,
// while an `async fn` service would proxy without blocking. A persistent
// monitor connection turns provider death into provision withdrawal (R2/R3).

import type { Context } from 'cordis'
import { execFileSync } from 'node:child_process'
import crypto from 'node:crypto'
import fs from 'node:fs'
import net from 'node:net'
import tls from 'node:tls'

// The declared-`Secret[T]` value registry an emitted program fills at both ends
// of a marking (item 421 F6). Imported rather than restated: the seam's error
// channel and the host trace are two sinks on ONE marking, and a second set of
// remembered values would be a second thing to keep in step.
import { redactText } from './runtime.ts'

// item 443 / issue #122: the operator E-Stop. Once an operator arms the latch,
// this process must stop dispatching NEW crossings — the seam is where a node
// child does that (`estopEngaged` reads the same latch the py runtime and the
// conductor read). See `estop.ts` and docs/design/443-estop.md.
import { beginCrossing, endCrossing, estopEngaged } from './estop.ts'

// --- seam endpoints: a local UDS (default) or a network TCP + mTLS seam -------
//
// The node client mirrors backends/python/bridge.py's `Endpoint`/`TlsConfig`
// (docs/network-placement.md): a bare socket-path string is a local UDS (full
// back-compat), and a `{ host, port, tls }` object is a network seam reached
// over TCP wrapped in mutual TLS. The provider (py, item 56) demands the
// consumer's certificate (`CERT_REQUIRED`) and the consumer verifies the
// provider's against the same CA — a network seam is "the two processes holding
// CA-signed certs", not "whoever can reach the port". The canonical value
// codec, the seam deadline (item 54) and reactive withdrawal on peer death all
// apply unchanged over TCP; only the address family and the TLS wrap differ.

export interface TlsPaths {
  cert: string
  key: string
  ca: string
  identity: string
  server_hostname?: string
}

export interface NetworkEndpoint {
  host: string
  port: number
  tls: TlsPaths
}

/** A seam target: a UDS path (legacy/local) or a network TCP+mTLS endpoint. */
export type SeamTarget = string | NetworkEndpoint

function isNetwork(target: SeamTarget): target is NetworkEndpoint {
  return typeof target !== 'string' && target != null && typeof target.host === 'string'
}

/** A seam call that outlived its deadline: the provider is neither answering nor
 *  gone — it hung. The node mirror of backends/python/bridge.py's `SeamDeadline`
 *  (a distinguishable fault, disjoint from a peer death and from a remote
 *  error), so a caller — or a test — can tell a hang apart by kind. */
export class SeamDeadlineError extends Error {
  readonly key: string
  readonly method: string
  readonly deadlineMs: number
  constructor(key: string, method: string, deadlineMs: number) {
    super(`revl: seam call ${key}.${method} exceeded its ${deadlineMs}ms deadline`)
    this.name = 'SeamDeadlineError'
    this.key = key
    this.method = method
    this.deadlineMs = deadlineMs
  }
}

// One-shot client: connect (UDS or TCP+mTLS), send one request line, print the
// reply line, exit once it is written. Run as `node -e`, fed the target and the
// deadline via the environment and the request, of any size, on standard input.
// A wedged provider trips the in-child deadline timer and the child prints a
// `{ seamDeadline: true }` reply rather than hanging; a TCP refusal (provider
// still coming up) is retried, so start order stays irrelevant for an acyclic
// process graph. A cycle over PROCESSES (each side requiring a key the other
// provides) would exhaust the retries on both sides instead; what makes that
// unreachable is a plan-time gate, not this loop —
// `placement.process_cycle_refusal` proves the process graph acyclic before any
// child is spawned (item 171). Background: design/438-petri-reachability.md §5.2.
const CLIENT_SRC = `
const net = require('node:net')
const tls = require('node:tls')
const fs = require('node:fs')
const mode = process.env.BRIDGE_MODE
const deadlineMs = process.env.BRIDGE_DEADLINE_MS ? Number(process.env.BRIDGE_DEADLINE_MS) : 0
let attempts = 0
let timer = null
let sent = false
let answered = false
function reply(line) {
  if (answered) return
  answered = true
  clearTimeout(timer)
  process.stdout.write(line, () => process.exit(0))
}
const done = (obj) => reply(JSON.stringify(obj))
if (deadlineMs > 0) {
  timer = setTimeout(() => done({ ok: false, seamDeadline: true, error: 'seam call exceeded ' + deadlineMs + 'ms deadline' }), deadlineMs)
}
const request = fs.readFileSync(0)
if (request.at(-1) !== 10) process.exit(1) // the caller died before it had sent it all
function dial() {
  let s
  if (mode === 'tcp') {
    s = tls.connect({
      host: process.env.BRIDGE_HOST,
      port: Number(process.env.BRIDGE_PORT),
      ca: fs.readFileSync(process.env.BRIDGE_CA),
      cert: fs.readFileSync(process.env.BRIDGE_CERT),
      key: fs.readFileSync(process.env.BRIDGE_KEY),
      servername: process.env.BRIDGE_SERVERNAME || process.env.BRIDGE_HOST,
    })
    s.on('secureConnect', () => { sent = true; s.write(request) })
  } else {
    s = net.connect(process.env.BRIDGE_SOCK)
    s.on('connect', () => { sent = true; s.write(request) })
  }
  s.setEncoding('utf8')
  let buf = ''
  s.on('data', (d) => {
    const i = d.indexOf('\\n')
    if (i < 0) { buf += d; return }
    // The reply line is passed through VERBATIM (issue #1566): a parse and
    // re-stringify here rounds an Int past 2^53 before the parent sees it.
    s.destroy()
    reply(buf + d.slice(0, i))
  })
  // Once the request has started to go out, the provider may have run the call:
  // sending it again could run it twice (issue #4259).
  const lost = (why) => done({ ok: false, error: 'the provider was lost during the call, which may have run: ' + why })
  // Before a TLS handshake is done, 'error' follows and redials.
  s.on('end', () => { if (sent) lost('it closed the connection') })
  s.on('error', (e) => {
    s.destroy()
    if (sent) lost(e.code ?? 'connection error')
    else if (++attempts > 100) done({ ok: false, error: 'bridge connect failed' })
    else setTimeout(dial, 50) // provider may still be coming up
  })
}
dial()
`

// The seam codec (docs/interop-bridge.md, "Canonical value encoding").
//
// One walk, `cross`, codes a value by its DECLARED type, in both directions:
// `encodeAs` writes the wire text of a native value, `decodeAs` reads a parsed
// wire value back. The conductor puts the declared types in a node process's
// spec (`src/revl/placement.py` `seam_typing`). The type decides and never the
// shape: a record whose fields are named `kind` and `value` looks exactly like
// this tier's native variant (issue #4208), a `Map` and a record are both JSON
// objects (issue #4207), and nothing on the wire says which numbers are `Int`s,
// a `bigint` here (issue #1566).

/** One method's declared types, as IR type strings (`Int`, `List[Pair]`). */
export interface SeamSignature {
  names?: string[]
  params: Array<string | null>
  returns: string | null
}

/** What a node process knows about the types crossing its seams. */
export interface SeamTyping {
  signatures: Record<string, Record<string, SeamSignature>>
  types: Record<string, any>
}

/** A value that does not fit its declared type, or a type with no wire form.
 *  The text is made of declared names only (parameter, field, case, type) and
 *  never of the value. */
export class SeamTypeError extends TypeError {
  override name = 'SeamTypeError'
}

/** Set an OWN data property, never the inherited `__proto__` accessor: a plain
 *  `rec['__proto__'] = v` REPLACES `rec`'s prototype, so a peer could hand the
 *  decoded record inherited properties that no structural check sees (CodeQL
 *  `js/remote-property-injection`, alerts 94 and 95). */
function ownSet(rec: Record<string, unknown>, k: string, v: unknown): void {
  Object.defineProperty(rec, k, {
    value: v, enumerable: true, writable: true, configurable: true,
  })
}

// A non-finite Float is a bare word on the wire, as py writes and reads it.
// JSON.parse takes no such word, so each is read as a number literal: two that
// overflow, and one no encoder writes, which the reviver turns into NaN.
const NAN_LITERAL = '-0e9999'
const WORDS: Record<string, string> = {
  NaN: ` ${NAN_LITERAL} `, Infinity: ' 1e9999 ', '-Infinity': ' -1e9999 ',
}

/** `text` with each word outside a string replaced, in one pass. */
function replaceWords(text: string): string {
  let [json, from] = ['', 0]
  for (let i = 0; i < text.length; i++) {
    if (text[i] === '"') {
      for (i++; i < text.length && text[i] !== '"'; i++) if (text[i] === '\\') i++
    } else if (text[i] === 'N' || text[i] === 'I' || text[i] === '-') {
      const word = Object.keys(WORDS).find((w) => text.startsWith(w, i))
      if (!word) continue
      json += text.slice(from, i) + WORDS[word]
      from = i + word.length
      i = from - 1
    }
  }
  return json + text.slice(from)
}

/** JSON.parse that reads the non-finite words and keeps an integer literal past
 *  2^53 exact, as a `bigint` (the reviver's `source` is the literal's own text).
 *  A text it cannot read is a `SeamTypeError` like every coding error. */
export function parseWire(text: string): any {
  try {
    const json = /NaN|Infinity/.test(text) ? replaceWords(text) : text
    return JSON.parse(json, function (this: unknown, _key: string, value: unknown,
      context?: { source?: string }) {
      if (typeof value !== 'number' || typeof context?.source !== 'string') return value
      if (context.source === NAN_LITERAL) return NaN
      return !Number.isSafeInteger(value) && /^-?\d+$/.test(context.source)
        ? BigInt(context.source) : value
    } as (this: unknown, key: string, value: unknown) => unknown)
  } catch {
    throw new SeamTypeError('the seam message is not readable JSON')
  }
}

function splitTypeArgs(inner: string): string[] {
  const out: string[] = []
  let depth = 0
  let start = 0
  for (let i = 0; i < inner.length; i++) {
    const c = inner[i]
    if (c === '[' || c === '(') depth++
    else if (c === ']' || c === ')') depth--
    else if (c === ',' && depth === 0) {
      out.push(inner.slice(start, i).trim())
      start = i + 1
    }
  }
  out.push(inner.slice(start).trim())
  return out
}

function typeHead(type: string): { head: string; args: string[] } {
  const t = type.trim()
  const open = t.indexOf('[')
  if (open < 0 || !t.endsWith(']')) return { head: t, args: [] }
  const head = t.slice(0, open).trim()
  const args = splitTypeArgs(t.slice(open + 1, -1))
  // A qualifier marks a value and leaves its shape (`src/revl/taint.py` `_QUALIFIERS`).
  const qualified = args.length === 1 ? /^(Untrusted|Trusted|Secret|Retained)$/.test(head)
    : args.length === 2 && head === 'Retained'
  return qualified ? typeHead(args[0]) : { head, args }
}

/** A generic type's parameters replaced by the arguments it was used with. */
function substitute(type: string, env: Record<string, string>): string {
  const { head, args } = typeHead(type)
  if (args.length === 0) return Object.hasOwn(env, head) ? env[head] : head
  return `${head}[${args.map((a) => substitute(a, env)).join(', ')}]`
}

/** A Float's wire text, as py writes it: the non-finite words, the sign of zero,
 *  and `3.0` for a whole number, which a py provider reads as an int without. */
const floatText = (x: number): string =>
  (Object.is(x, -0) ? '-0' : String(x)).replace(/^-?\d+$/, '$&.0')

/** An object from its coded entries: the wire text, or an own-property record. */
function objectOf(entries: Array<[string, unknown]>, out: Out): unknown {
  if (out) return `{${entries.map(([k, v]) => `${JSON.stringify(k)}:${v}`).join(',')}}`
  const rec: Record<string, unknown> = {}
  for (const [k, v] of entries) ownSet(rec, k, v)
  return rec
}

/** A value no declared type describes: an erased `Any` or `Value`, or a method
 *  with no declared return. It crosses as it is, a variant by its tag: on the
 *  wire nothing else holds `$kind`, and here one is known by a declared case
 *  name. Where a declared record has the same fields, nothing tells them apart. */
function crossUntyped(v: unknown, types: Record<string, any>, out: Out, at: string): unknown {
  const go = (x: unknown) => crossUntyped(x, types, out, at)
  if (Array.isArray(v)) return out ? `[${Array.from(v, go).join(',')}]` : v.map(go)
  if (v && typeof v === 'object' && !ArrayBuffer.isView(v)) {
    const o = v as Record<string, unknown>
    if (!out && typeof o.$kind === 'string') {
      return '$value' in o ? { kind: o.$kind, value: go(o.$value) } : { kind: o.$kind }
    }
    const keys = Object.keys(o).sort().join()
    if (out && (keys === 'kind' || keys === 'kind,value')) {
      const decls = Object.values(types)
      const cases = [{ name: 'Ok' }, { name: 'Err' }, ...decls.flatMap((d) => d.cases ?? [])]
      if (cases.some((c) => c.name === o.kind)) {
        if (decls.some((d) => Object.keys(d.fields ?? {}).sort().join() === keys)) {
          throw new SeamTypeError(`${at}a variant and a record look alike here: declare the type`)
        }
        return objectOf([['$kind', go(o.kind)], ...('value' in o ? [['$value', go(o.value)] as [string, unknown]] : [])], out)
      }
    }
    const entries: Array<[unknown, unknown]> = v instanceof Map ? [...v] : Object.entries(o)
    return objectOf(entries.filter(([, x]) => x !== undefined).map(([k, x]) => [String(k), go(x)]), out)
  }
  if (!out) return v
  if (v === null || v === undefined) return 'null'
  if (typeof v === 'number') return Object.is(v, -0) ? '-0.0' : String(v)
  if (typeof v === 'bigint') return v.toString()
  if (typeof v === 'string' || typeof v === 'boolean') return JSON.stringify(v)
  if (out === 'print') return JSON.stringify(v) ?? 'null'
  throw new SeamTypeError(`${at}a host value has no wire form`)
}

/** `true` writes, `false` reads, `'print'` writes what need not cross (`Bytes` too). */
type Out = boolean | 'print'

const BUILT_IN = /^(Opt|Unit|Str|Bool|Int|Int32|Float|Bytes|List|Map|Result|Any|Value)$/

/** `v` coded as `type` declares: its wire text when `out`, else its native
 *  value from the parsed wire. `at` is the path of declared names so far. */
function cross(v: unknown, type: string | null | undefined, types: Record<string, any>,
  out: Out, at: string): unknown {
  if (type == null) return crossUntyped(v, types, out, at)
  const { head, args } = typeHead(type)
  const bad = () => new SeamTypeError(`${at}expected ${type}`)
  const go = (x: unknown, t: string | null, step = '') =>
    cross(x, t, types, out, step ? `${at}${step}: ` : at)
  const o = v as Record<string, unknown>
  const isObject = v !== null && typeof v === 'object' && !Array.isArray(v) && !ArrayBuffer.isView(v)

  // `$value` is written for every case that declares a payload, and only then.
  const tagged = (cases: Array<{ name: string; payload?: string | null }>): unknown => {
    const [kind, value] = out ? ['kind', 'value'] : ['$kind', '$value']
    const arm = isObject ? cases.find((c) => c.name === o[kind]) : undefined
    if (!arm || (arm.payload == null && o[value] != null)) throw bad()
    const entries: Array<[string, unknown]> =
      [[out ? '$kind' : 'kind', out ? JSON.stringify(arm.name) : arm.name]]
    if (arm.payload != null) {
      entries.push([out ? '$value' : 'value', go(o[value], arm.payload, arm.name)])
    }
    return objectOf(entries, out)
  }

  // Only an OWN name declares a type: `types.constructor` is not a declaration.
  const decl = Object.hasOwn(types, head) ? types[head] : null
  if (decl?.kind === 'variant' || decl?.kind === 'record') {
    const env: Record<string, string> = {}
    ;(decl.params ?? []).forEach((p: string, i: number) => { if (args[i]) ownSet(env, p, args[i]) })
    try {
      if (decl.kind === 'variant') {
        return tagged((decl.cases ?? []).map((c: any) =>
          ({ name: c.name, payload: c.payload == null ? null : substitute(c.payload, env) })))
      }
      const fields = (decl.fields ?? {}) as Record<string, string>
      if (!isObject || v instanceof Map || (!out && Object.hasOwn(o, '$kind'))) throw bad()
      const names = new Set([...Object.keys(o), ...Object.keys(fields)])
      return objectOf([...names].filter((k) => Object.hasOwn(fields, k) || o[k] !== undefined)
        .map((k) => [k, Object.hasOwn(fields, k) ? go(o[k], substitute(fields[k], env), k)
          : go(o[k], null, 'an undeclared field')]), out)
    } catch (refused) {
      // Under a declared built-in name (`type Unit = { a: Int }`) the compiler
      // takes a value of either, so this may still be the built-in's own.
      if (!BUILT_IN.test(head) || (head === 'Unit' && v != null)) throw refused
    }
  }

  switch (head) {
    // This tier's `None` is `undefined`, the wire's is `null` (issue #1619).
    case 'Opt':
      if (v === null || v === undefined) return out ? 'null' : undefined
      return go(v, args[0])
    case 'Unit':
      return out ? 'null' : undefined
    case 'Str':
    case 'Bool':
      if (typeof v !== (head === 'Str' ? 'string' : 'boolean')) throw bad()
      return out ? JSON.stringify(v) : v
    case 'Int':
    case 'Int32': {
      if (typeof v !== 'bigint' && !Number.isInteger(v)) throw bad()
      const n = BigInt(v as bigint | number)
      if (n !== BigInt.asIntN(head === 'Int' ? 64 : 32, n)) throw bad()
      return out ? n.toString() : head === 'Int' ? n : Number(n)
    }
    case 'Float':
      if (typeof v !== 'number' && typeof v !== 'bigint') throw bad()
      return out ? floatText(Number(v)) : Number(v)
    case 'Bytes':
      if (out === 'print' && v instanceof Uint8Array) return JSON.stringify(v)
      throw new SeamTypeError(`${at}Bytes has no wire form`)
    case 'List': {
      if (!Array.isArray(v)) throw bad()
      const items = Array.from(v, (x) => go(x, args[0], 'a list item'))
      return out ? `[${items.join(',')}]` : items
    }
    case 'Map': {
      if (!isObject) throw bad()
      const key = typeHead(args[0]).head
      const entries = (v instanceof Map ? [...v] : Object.entries(o)).map(([k, x]) => {
        // An object key is text, so an `Int` key crosses as its digits. A tag
        // is what `$kind` means on the wire, so no sent map may hold that key.
        if (out ? k === '$kind' : key !== 'Str' && !/^(0|-?[1-9]\d*)$/.test(k)) throw bad()
        const coded = go(key === 'Str' || out ? k : BigInt(k), args[0], 'a map key')
        return [out ? String(k) : coded, go(x, args[1], 'a map value')] as [string, unknown]
      })
      return out ? objectOf(entries, out) : new Map(entries)
    }
    case 'Result':
      return tagged([{ name: 'Ok', payload: args[0] }, { name: 'Err', payload: args[1] }])
  }

  return crossUntyped(v, types, out, at)
}

/** `cross` from the top. `where` names the parameter or the reply. Any
 *  other failure (a value nested past the stack) becomes a coding error too. */
function crossAt(v: unknown, type: string | null | undefined, types: Record<string, any>,
  out: Out, where: string): unknown {
  const at = where && `${where}: `
  try {
    return cross(v, type, types, out, at)
  } catch (error) {
    if (error instanceof SeamTypeError) throw error
    throw new SeamTypeError(`${at}the value cannot be coded as ${type ?? 'JSON'}`)
  }
}

/** The wire TEXT of a native value, as `type` declares. */
export function encodeAs(v: unknown, type: string | null | undefined,
  types: Record<string, any> = {}, where = '', out: true | 'print' = true): string {
  return crossAt(v, type, types, out, where) as string
}

/** The native value of a parsed wire value (`parseWire`), as `type` declares. */
export function decodeAs(v: unknown, type: string | null | undefined,
  types: Record<string, any> = {}, where = ''): unknown {
  return crossAt(v, type, types, false, where)
}

/** The declared signature of `key.method`, when the spec carried one. */
export function signatureOf(typing: SeamTyping | null | undefined, key: string,
  method: string): SeamSignature | null {
  return typing?.signatures?.[key]?.[method] ?? null
}

/** How an error names argument `i`: its place, and its declared name. */
export function argumentName(sig: SeamSignature | null, i: number, call: string): string {
  return `argument ${i} of ${call}${sig?.names?.[i] ? ` (\`${sig.names[i]}\`)` : ''}`
}

// --- item 118: the correlation envelope this consumer stamps on every call ---
//
// The py consumer (backends/python/bridge.py `_Client`, src/revl/deploy.py
// `seal`) rides a `correlation` member on the JSON-line request, and the
// provider's `CorrelationGuard` refuses a call that does not carry one. Node had
// NO correlation parameter at all, so a node consumer of a guarded UDS seam sent
// a pre-118 request and would be refused as `malformed-envelope` — which is why
// src/revl/placement.py refused to install the guard whenever any consumer was
// on this tier, leaving that provider unguarded. This is the missing half.
//
// Sealing is byte-exact with the py side or it is worthless: the tag is an
// HMAC-SHA256 over the CANONICAL bytes of the envelope minus its own `auth`
// member, and canonical means `revl.attest._canonical_bytes` — JSON with sorted
// keys, no whitespace, UTF-8. `JSON.stringify(obj, sortedKeys)` is that
// spelling: the replacer-array form emits members in the array's order, and
// stringify already writes compact separators.

/** What placement.py ships in a proxy entry's `correlation` block. `secret` is
 *  present on a LOCAL (UDS) seam, where the HMAC is the only thing binding the
 *  claimed identity to a real caller, and ABSENT on a network seam, where the
 *  mTLS handshake has already bound it and the receiving
 *  `TransportReplayGuard` scopes dedup by that proven identity instead. */
export interface CorrelationSpec {
  composition_id: string
  peer_identity: string
  secret?: string
  generation?: number
}

/** A per-call envelope: either a spec this bridge stamps from, or a callable
 *  the caller supplies (the shape the py client also accepts). */
export type Correlation =
  | CorrelationSpec
  | ((key: string, method: string) => Record<string, unknown>)

function canonicalBytes(wire: Record<string, unknown>): string {
  const keys = Object.keys(wire).filter((k) => k !== 'auth').sort()
  return JSON.stringify(wire, keys)
}

/** The envelope for one crossing. A fresh `idempotency_key` per call, so a
 *  captured request replayed against the provider collides with the crossing
 *  already admitted and is refused — the same discipline the py consumer keeps
 *  (src/revl/_process_runner.py). */
export function sealCorrelation(
  spec: CorrelationSpec,
  key: string,
  method: string,
): Record<string, unknown> {
  const wire: Record<string, unknown> = {
    composition_id: spec.composition_id,
    generation: spec.generation ?? 0,
    peer_identity: spec.peer_identity,
    effect_id: `${key}.${method}`,
    realm: null,
    idempotency_key: crypto.randomUUID().replace(/-/g, ''),
    parent_effect: null,
  }
  if (spec.secret) {
    wire.auth = crypto
      .createHmac('sha256', Buffer.from(spec.secret, 'hex'))
      .update(canonicalBytes(wire), 'utf8')
      .digest('hex')
  }
  return wire
}

function correlationFor(
  correlation: Correlation | null,
  key: string,
  method: string,
): Record<string, unknown> | null {
  if (correlation == null) return null
  if (typeof correlation === 'function') return correlation(key, method)
  return sealCorrelation(correlation, key, method)
}

/** Environment for the one-shot client, per seam target (UDS or TCP+mTLS). */
function clientEnv(target: SeamTarget, deadlineMs: number | null): NodeJS.ProcessEnv {
  const base: NodeJS.ProcessEnv = { ...process.env }
  if (deadlineMs != null) base.BRIDGE_DEADLINE_MS = String(Math.max(1, Math.round(deadlineMs)))
  if (isNetwork(target)) {
    return {
      ...base,
      BRIDGE_MODE: 'tcp',
      BRIDGE_HOST: target.host,
      BRIDGE_PORT: String(target.port),
      BRIDGE_CERT: target.tls.cert,
      BRIDGE_KEY: target.tls.key,
      BRIDGE_CA: target.tls.ca,
      BRIDGE_SERVERNAME: target.tls.server_hostname ?? target.host,
    }
  }
  return { ...base, BRIDGE_MODE: 'uds', BRIDGE_SOCK: target }
}

/** One blocking seam round-trip to `target`. `deadlineMs` bounds the reply: a
 *  wedged provider surfaces as a `SeamDeadlineError` (a hang), a dropped
 *  connection as a plain `Error` (a death), a provider-side failure as the
 *  marshalled error — the same three disjoint fault kinds as the py client.
 *  The marshalled error is scrubbed on THIS side as well as the provider's
 *  (item 421 F5), so a peer that does not scrub cannot hand this process back
 *  the values this process is holding. */
function seamCall(
  target: SeamTarget,
  key: string,
  method: string,
  args: unknown[],
  deadlineMs: number | null,
  correlation: Correlation | null = null,
  typing: SeamTyping | null = null,
): unknown {
  const envelope = correlationFor(correlation, key, method)
  const sig = signatureOf(typing, key, method)
  const call = `${key}.${method}`
  const sent = args.map((a, i) =>
    encodeAs(a, sig?.params[i], typing?.types, argumentName(sig, i, call)))
  // Absent a correlation the request line is byte-identical to the pre-118
  // wire, so an unguarded seam is untouched by this.
  const request = `{"key":${JSON.stringify(key)},"method":${JSON.stringify(method)},`
    + `"args":[${sent.join(',')}]${envelope ? `,"correlation":${JSON.stringify(envelope)}` : ''}}`
  let out: string
  try {
    out = execFileSync(process.execPath, ['-e', CLIENT_SRC], {
      env: clientEnv(target, deadlineMs),
      input: request + '\n',
      encoding: 'utf8',
      // Backstop the in-child deadline timer: if the child itself wedges, kill
      // it a little past the seam deadline and treat that as the same breach.
      timeout: deadlineMs != null ? Math.round(deadlineMs) + 5000 : undefined,
      maxBuffer: 64 * 1024 * 1024,
    })
  } catch (error) {
    const { code } = error as { code?: string }
    if (code === 'ETIMEDOUT') throw new SeamDeadlineError(key, method, deadlineMs ?? 0)
    if (code === 'ENOBUFS') throw new Error(`revl: the reply of ${call} is over 64 MB`)
    throw error
  }
  const reply = parseWire(out)
  if (reply?.seamDeadline) throw new SeamDeadlineError(key, method, deadlineMs ?? 0)
  // item 421 F5 — the consumer runs the same two-stage scrub the provider does,
  // rather than trusting that it already ran. `serve` funnels every dispatch
  // error through `seamFailure`, so a peer running THIS tier is already clean
  // and this pass is the identity on its reply: the argument needles are the
  // values this call sent, which the provider has already replaced, and the
  // registry holds nothing the reply still quotes. It bites on the peer that is
  // not this tier's `serve` — a non-revl implementation, or one predating F5 —
  // where the error text arrives verbatim and the consumer's own argument
  // values and registered secrets would otherwise be handed to whatever handler
  // logs the thrown error. Same `seamFailure`, same two markers, so a consumer
  // cannot tell which side redacted, and does not need to.
  if (!reply?.ok) throw new Error(seamFailure(reply?.error ?? 'the reply is not readable', args))
  return decodeAs(reply.value, sig?.returns, typing?.types, `the reply of ${call}`)
}

/** Watch a provider for death: connect an idle monitor to `target` (UDS or
 *  TCP+mTLS) and call `onLost` once when the connection drops after having been
 *  established (peer death — the mTLS monitor EOFs exactly as the UDS one does).
 *  Returns a handle whose `close()` tears the monitor down without firing. */
export function watchPeer(
  target: SeamTarget,
  onLost: () => void,
): { close: () => void; ready: Promise<void> } {
  let fired = false
  let closed = false
  let everConnected = false
  let monitor: net.Socket | tls.TLSSocket
  let markReady: () => void
  const ready = new Promise<void>((resolve) => { markReady = resolve })
  const established = () => {
    everConnected = true
    markReady()
  }
  const connect = () => {
    if (closed) return
    if (isNetwork(target)) {
      monitor = tls.connect({
        host: target.host,
        port: target.port,
        ca: fs.readFileSync(target.tls.ca),
        cert: fs.readFileSync(target.tls.cert),
        key: fs.readFileSync(target.tls.key),
        servername: target.tls.server_hostname ?? target.host,
      })
      monitor.on('secureConnect', established)
    } else {
      monitor = net.connect(target)
      monitor.on('connect', established)
    }
    monitor.on('error', () => {}) // a 'close' event always follows
    monitor.on('close', () => {
      if (closed) return
      if (!everConnected) {
        setTimeout(connect, 50) // provider not up yet; keep trying
        return
      }
      if (fired) return
      fired = true
      onLost()
    })
  }
  connect()
  return {
    ready,
    close() {
      closed = true
      try {
        monitor?.destroy()
      } catch {
        /* best-effort */
      }
    },
  }
}

/** A cordis component that provides `key` via a proxy forwarding to `target`
 *  (a UDS path, or a `{ host, port, tls }` network TCP+mTLS endpoint), plus
 *  `onPeerLost` to observe the provider's death. `deadlineMs` bounds each seam
 *  call; on a **network** seam a breached deadline is treated as a lost peer and
 *  triggers reactive withdrawal (a wedged remote provider is, to a consumer,
 *  indistinguishable from a dead one — the seam is unusable either way), while a
 *  local UDS seam keeps the death-only withdrawal it always had.
 *
 *  `correlation` (item 118) is the envelope stamped on every call: a
 *  `CorrelationSpec` from the placement spec (sealed with its `secret` on a UDS
 *  seam, unsealed on a network one), or a callable returning a wire envelope.
 *  Absent, the request line is byte-identical to the pre-118 wire. */
export function makeProxy(
  key: string,
  methods: string[],
  target: SeamTarget,
  deadlineMs: number | null = null,
  correlation: Correlation | null = null,
  typing: SeamTyping | null = null,
) {
  const lostCallbacks: Array<() => void> = []
  let fired = false
  const fireLost = () => {
    if (fired) return
    fired = true
    for (const cb of lostCallbacks) cb()
  }
  const network = isNetwork(target)
  const monitor = watchPeer(target, fireLost)

  const proxy: Record<string, (...args: unknown[]) => unknown> = {}
  for (const method of methods) {
    proxy[method] = (...args: unknown[]) => {
      // item 443 / issue #122 — the DISPATCH side of the E-Stop seam. Slice 1
      // stopped this process ACCEPTING new crossings at `serve`; this stops it
      // DISPATCHING them. A node process is a consumer as well as a provider —
      // it holds a proxy to every seam it depends on — and the py design puts
      // `_estop_check` at every point that dispatches OR accepts a crossing.
      // So once the latch is armed, the outgoing call is REFUSED before it is
      // dispatched: nothing new crosses the boundary. It THROWS rather than
      // firing `fireLost`, because a halt is not a peer death: reactive
      // withdrawal would propagate a cooperative teardown to this proxy's
      // dependents, which is exactly the graceful unwind the E-Stop exists to
      // avoid. The refused caller's attempt lands in item 440's ambiguous tier,
      // the designed outcome of a halt (docs/design/443-estop.md).
      if (estopEngaged()) {
        throw new Error(
          `revl E-Stop engaged: this process is HALTED and refuses to dispatch ` +
            `new crossings (key ${key}, method ${method}) — docs/design/443-estop.md`,
        )
      }
      // item 443 / issue #122 — record this dispatched crossing as in flight
      // for the duration of the round-trip. `seamCall` is synchronous, so a
      // halt cannot land BETWEEN the gate above and here; but a crossing whose
      // reply never arrives (a wedged provider) stays in the registry until the
      // seam gives up, and if the button is hit meanwhile this outgoing call is
      // the AMBIGUOUS one — dispatched, its completion never recorded (item
      // 440). `finally` clears it whether the call returns or throws.
      const seq = beginCrossing(key, method, 'dispatch')
      try {
        return seamCall(target, key, method, args, deadlineMs, correlation, typing)
      } catch (error) {
        // A network seam that breaches its deadline withdraws: the remote
        // provider is unreachable-in-time, so the consumer stops depending on
        // it rather than re-attempting against a wedged machine.
        if (network && error instanceof SeamDeadlineError) fireLost()
        throw error
      } finally {
        endCrossing(seq)
      }
    }
  }

  const component = {
    name: `${key[0].toUpperCase()}${key.slice(1)}Proxy`,
    inject: [] as string[],
    provide: [key],
    apply(ctx: Context) {
      ctx.effect(function* () {
        yield () => monitor.close()
        yield (ctx as any).provide(key, proxy)
      }, `${key}-proxy/body`)
    },
  }

  return {
    component,
    proxy,
    onPeerLost: (cb: () => void) => lostCallbacks.push(cb),
    monitorReady: monitor.ready,
    close: () => monitor.close(),
  }
}

/** Normalize `serve`'s exports to key -> allowed method names.
 *
 *  Two accepted forms, mirroring backends/python/bridge.py:
 *  - `{ key: [method, ...] }` — the *declared* form: the service's own
 *    operation list, read off the IR (src/revl/placement.py ships it in the
 *    process spec), so the stub admits exactly what the `service` declaration
 *    admits.
 *  - `string[]` — the legacy key-only form (demo/bridge_ts_adt.mts). With no
 *    declared list the allowlist is derived at dispatch time from the provided
 *    object's own function-valued properties: weaker (it trusts the object,
 *    not the interface) but still an allowlist. */
function exportTable(
  exports: string[] | Record<string, string[]>,
): Map<string, Set<string> | null> {
  const table = new Map<string, Set<string> | null>()
  if (Array.isArray(exports)) {
    for (const key of exports) table.set(key, null)
  } else {
    for (const [key, methods] of Object.entries(exports)) table.set(key, new Set(methods ?? []))
  }
  return table
}

function publicMethods(service: unknown): Set<string> {
  const names = new Set<string>()
  for (let o = service as Record<string, unknown> | null; o && o !== Object.prototype; o = Object.getPrototypeOf(o)) {
    for (const name of Object.getOwnPropertyNames(o)) {
      if (name === 'constructor' || name.startsWith('_')) continue
      try {
        if (typeof (service as Record<string, unknown>)[name] === 'function') names.add(name)
      } catch {
        /* a getter that throws is not a method */
      }
    }
  }
  return names
}

// --- what a failure may carry BACK across the seam (item 421 F5) -------------
//
// Mirror of `backends/python/bridge.py`'s `seam_failure` / `confidential.py`
// `redact_call_text`, spelled locally because this file is loaded standalone by
// the node consumer and imports nothing from the runtime.
//
// The consumer is on the other side of a trust boundary. A forward crossing into
// a declared `Secret[T]` receiver authorises disclosure TO THE RECEIVER; it does
// not authorise the error channel to perform the reverse crossing the checker
// refuses statically. And the trigger needs no author interpolation: a plain
// `store.get(token)` miss throws a message quoting the token. So every argument
// value this call was made with is scrubbed out of the host error text, while the
// error's TYPE and the sentence around it survive, so the reply is still worth
// reading, just without the caller's bytes in it.

/** The placeholder a caller's own argument is rendered as inside seam error
 *  text. Must equal `confidential.REDACTED_ARG` on the python tier: a polyglot
 *  seam should produce the SAME marker whichever tier answered. */
export const REDACTED_ARG = '<redacted:arg>'

// An argument shorter than this is left alone: below it a substring match is a
// coin flip against ordinary English and replacing it would shred the
// diagnostic for no confidentiality gain. Same bound as the python tier.
const MIN_MATCHABLE_ARG = 3

function argNeedles(value: unknown, into: Set<string>): void {
  if (value === null || value === undefined || typeof value === 'boolean') return
  if (typeof value === 'string') {
    if (value.length >= MIN_MATCHABLE_ARG) into.add(value)
    return
  }
  if (typeof value === 'number' || typeof value === 'bigint') {
    const form = String(value)
    if (form.length >= MIN_MATCHABLE_ARG) into.add(form)
    return
  }
  if (Array.isArray(value)) {
    for (const item of value) argNeedles(item, into)
    return
  }
  if (typeof value === 'object') {
    // Values only: a record's KEYS are field names the author wrote, not the
    // caller's data, and erasing them would destroy the diagnostic's shape. A
    // `Map`'s keys are data.
    const items = value instanceof Map ? [...value].flat() : Object.values(value)
    for (const item of items) argNeedles(item, into)
  }
}

/** The error text a seam failure is allowed to carry: this call's own argument
 *  values replaced by `REDACTED_ARG`, and THEN every value a declared
 *  `Secret[T]` marking registered replaced by `REDACTED_SECRET`. Longest needle
 *  first within each stage, so one that contains another leaves no tail behind.
 *
 *  Runs on BOTH sides of the crossing. The provider funnels the error it is
 *  about to send through it; the consumer funnels the error it just received
 *  through it before throwing (item 421 F5). A provider that already scrubbed
 *  leaves nothing for the consumer's pass to match, so the second application
 *  is the identity — and a provider that did not scrub is caught by it. The
 *  scrub is cheap and idempotent, so it is not worth the consumer's assuming
 *  its peer's implementation.
 *
 *  Two stages because they answer two different questions, and the second one
 *  the arguments cannot answer. A held credential — a `Secret[T]` config field,
 *  a token an extern minted earlier — is not among THIS call's arguments, so
 *  the argument scrub never sees it, and a provider message that quotes it
 *  crossed the seam verbatim. `redactText` is the same registry the host trace
 *  already funnels through (item 421 F6), reused rather than restated: one
 *  marking, one set of remembered values, two sinks that read it.
 *
 *  The stages keep DISTINCT markers on purpose: `<redacted:arg>` says "a value
 *  the caller passed in was here", `<redacted:secret>` says "a declared
 *  `Secret[T]` was here", and a reader of a seam error should be able to tell
 *  which. Ordering matters only in that the argument scrub runs first, so an
 *  argument that is ALSO a registered secret is reported as the caller's own
 *  data — the more specific of the two facts. */
export function seamFailure(error: unknown, args: unknown[]): string {
  let text = String(error)
  const needles = new Set<string>()
  argNeedles(args ?? [], needles)
  for (const needle of [...needles].sort((a, b) => b.length - a.length)) {
    if (needle && text.includes(needle)) text = text.split(needle).join(REDACTED_ARG)
  }
  return redactText(text)
}

/** Provider side: export a declared surface from `ctx` over a Unix socket, so
 *  another process can proxy it. Dispatches each JSON call to the committed
 *  view `ctx[key][method](...args)` — but only after checking BOTH halves of
 *  the request against the declaration: an unknown key and an unknown method
 *  are refused identically, so the seam is exactly the enumerable surface the
 *  service declares (G8). The reply carries the value (or the error). */
export async function serve(
  ctx: Context,
  exports: string[] | Record<string, string[]>,
  socketPath: string,
  typing: SeamTyping | null = null,
): Promise<net.Server> {
  const table = exportTable(exports)

  const server = net.createServer((sock) => {
    sock.setEncoding('utf8') // a character split between two chunks stays whole
    let buf = ''
    sock.on('data', async (chunk) => {
      buf += chunk
      if (!chunk.includes('\n')) return // a long line is searched once, not per chunk
      let nl: number
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl)
        buf = buf.slice(nl + 1)
        if (!line) continue
        let reply: Record<string, unknown> | string
        // Hoisted so the catch can scrub the failing call's own arguments out of
        // the host error text (item 421 F5). A line that fails to parse never
        // assigns it, and an empty needle set leaves the text alone.
        let callArgs: unknown[] = []
        try {
          const req = parseWire(line) ?? {}
          callArgs = Array.isArray(req.args) ? req.args : []
          if (estopEngaged()) {
            // The E-Stop verdict, not a fault: an armed latch means an operator
            // hit the button, so this crossing is REFUSED before the service
            // method runs — nothing new crosses the boundary. The reply is an
            // error rather than a value, and (unlike a cooperative teardown) no
            // inverse is replayed and nothing is discharged: the caller's
            // attempt lands in item 440's ambiguous tier, which is the designed
            // outcome of a halt (docs/design/443-estop.md).
            reply = {
              ok: false,
              error:
                `revl E-Stop engaged: this process is HALTED and refuses new ` +
                `crossings (key ${req.key}, method ${req.method}) — ` +
                `docs/design/443-estop.md`,
            }
          } else if (!table.has(req.key)) {
            reply = { ok: false, error: `key ${req.key} is not exported by this process` }
          } else {
            const service = (ctx as any)[req.key]
            const allowed = table.get(req.key) ?? publicMethods(service)
            if (!allowed.has(req.method)) {
              const listed = [...allowed].sort().join(', ') || '(none)'
              reply = {
                ok: false,
                error: `method ${req.method} is not exported for key ${req.key} (exported: ${listed})`,
              }
            } else {
              // item 443 / issue #122 — record this accepted crossing as in
              // flight for the duration of the handler. If the operator hits
              // the button WHILE the handler runs, this crossing is the one the
              // halt inventory names AMBIGUOUS (item 440): it was dispatched and
              // its completion was never recorded, so it may or may not have
              // landed. `finally` clears it so a throwing handler leaves the
              // registry clean (`estop.ts::endCrossing`).
              const seq = beginCrossing(req.key, req.method, 'accept')
              try {
                // Without a signature the arguments pass as they arrived. The
                // needles are the decoded ones: a `Map`'s keys are data too.
                const sig = signatureOf(typing, req.key, req.method)
                const call = `${req.key}.${req.method}`
                if (sig) {
                  if (callArgs.length !== sig.params.length) {
                    throw new SeamTypeError(`${call} takes ${sig.params.length} argument(s)`)
                  }
                  callArgs = sig.params.map((type, i) =>
                    decodeAs(callArgs[i], type, typing?.types, argumentName(sig, i, call)))
                }
                let result = service[req.method](...callArgs)
                if (result && typeof result.then === 'function') result = await result
                reply = `{"ok":true,"value":${
                  encodeAs(result, sig?.returns, typing?.types, `the reply of ${call}`)}}`
              } finally {
                endCrossing(seq)
              }
            }
          }
        } catch (error) {
          reply = { ok: false, error: seamFailure(error, callArgs) }
        }
        sock.write((typeof reply === 'string' ? reply : JSON.stringify(reply)) + '\n')
      }
    })
    sock.on('error', () => {})
  })

  await new Promise<void>((resolve) => server.listen(socketPath, () => resolve()))
  return server
}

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
// reply line, exit. Run as `node -e`, fed the target/request/deadline via the
// environment. A wedged provider trips the in-child deadline timer and the child
// prints a `{ seamDeadline: true }` reply rather than hanging; a TCP refusal
// (provider still coming up) is retried, so start order stays irrelevant for an
// acyclic process graph. A cycle over PROCESSES (each side requiring a key the
// other provides) would exhaust the retries on both sides instead; what makes
// that unreachable is a plan-time gate, not this loop —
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
let secured = false
function done(obj) {
  if (timer) clearTimeout(timer)
  process.stdout.write(JSON.stringify(obj))
  process.exit(0)
}
if (deadlineMs > 0) {
  timer = setTimeout(() => done({ ok: false, seamDeadline: true, error: 'seam call exceeded ' + deadlineMs + 'ms deadline' }), deadlineMs)
}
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
    s.on('secureConnect', () => { secured = true; s.write(process.env.BRIDGE_REQ + '\\n') })
  } else {
    s = net.connect(process.env.BRIDGE_SOCK)
    s.on('connect', () => s.write(process.env.BRIDGE_REQ + '\\n'))
  }
  let buf = ''
  s.on('data', (d) => {
    buf += d
    const i = buf.indexOf('\\n')
    // The reply line is passed through VERBATIM (issue #1566): a parse and
    // re-stringify here rounds an Int past 2^53 before the parent sees it.
    if (i >= 0) { s.destroy(); if (timer) clearTimeout(timer); process.stdout.write(buf.slice(0, i)); process.exit(0) }
  })
  s.on('error', () => {
    s.destroy()
    // A TLS handshake failure (bad cert / wrong CA) is terminal — never retry it
    // away as if the provider were merely still coming up.
    if (mode === 'tcp' && secured) { done({ ok: false, error: 'bridge tls stream error' }) }
    if (++attempts > 100) { done({ ok: false, error: 'bridge connect failed' }) }
    else setTimeout(dial, 50) // provider may still be coming up
  })
}
dial()
`

// Canonical ADT/Result wire codec (docs/interop-bridge.md "Canonical value
// encoding"). The TS runtime ADT form is `{ kind, value? }` (records are plain
// objects, Opt is bare value | undefined). On the wire a tagged value is
// `{ "$kind": Case, "$value"?: payload }`; the `$kind` marker is what separates
// it from a record. So encode renames kind/value -> $kind/$value, decode the
// reverse, both recursively; records/arrays/scalars/null pass through.

function isNativeAdt(o: Record<string, unknown>): boolean {
  return typeof o.kind === 'string' && Object.keys(o).every((k) => k === 'kind' || k === 'value')
}

/** `Int` is a `bigint` on this tier, and the wire says `Int` crosses as a JSON
 *  *number* (docs/interop-bridge.md, "Canonical value encoding"). JSON.stringify
 *  THROWS on a bigint, so it has to convert here — and it refuses rather than
 *  rounding when the value is outside the range a JSON number holds exactly.
 *  Rounding at a seam is the silent precision loss this tier's BigInt port
 *  exists to remove; a 64-bit `Int` that does not fit the wire is a limit of
 *  the wire, and it should say so rather than hand over a different number. */
function bigintToWire(v: bigint): unknown {
  if (v > BigInt(Number.MAX_SAFE_INTEGER) || v < BigInt(Number.MIN_SAFE_INTEGER)) {
    // A JSON number has no size limit; only a JS `number` does. `JSON.rawJSON`
    // writes the exact digits (issue #1566), so a 64-bit `Int` crosses whole.
    const raw = (JSON as unknown as { rawJSON?: (text: string) => unknown }).rawJSON
    if (typeof raw !== 'function') {
      throw new RangeError(
        `revl: Int ${v} is outside the range a JS number represents exactly, and ` +
          `this node has no JSON.rawJSON to write its digits`,
      )
    }
    return raw(v.toString())
  }
  return Number(v)
}

/** Set an OWN data property, never the inherited `__proto__` accessor.
 *
 *  `rec[k] = v` is not a plain write. For `k === "__proto__"` it invokes the
 *  inherited accessor, which REPLACES `rec`'s prototype with `v` and defines no
 *  own property at all — so a peer that sends `{"__proto__": {...}}` hands the
 *  decoded record attacker-chosen INHERITED properties while `Object.keys(rec)`
 *  stays empty, and the forgery is invisible to every structural check the
 *  value later passes (CodeQL `js/remote-property-injection`, alerts 94 and 95).
 *  `defineProperty` writes the own property the key names, which is what every
 *  caller here means; for any other key it is the assignment it replaces. */
function ownSet(rec: Record<string, unknown>, k: string, v: unknown): void {
  Object.defineProperty(rec, k, {
    value: v, enumerable: true, writable: true, configurable: true,
  })
}

/** Bigints in an outbound value, and nothing else: the shape crosses as it is.
 *  `encodeAs` uses it where no declared type says that a `{ kind, value }`
 *  object is a variant (an undeclared shape, the opaque host `Value`). */
function encodeBigInts(v: unknown): unknown {
  if (typeof v === 'bigint') return bigintToWire(v)
  if (Array.isArray(v)) return v.map(encodeBigInts)
  if (v && typeof v === 'object' && !(v instanceof Map)) {
    const o = v as Record<string, unknown>
    const rec: Record<string, unknown> = {}
    for (const k of Object.keys(o)) ownSet(rec, k, encodeBigInts(o[k]))
    return rec
  }
  return v
}

export function encodeValue(v: unknown): unknown {
  if (typeof v === 'bigint') return bigintToWire(v)
  if (Array.isArray(v)) return v.map(encodeValue)
  if (v && typeof v === 'object' && !(v instanceof Map)) {
    const o = v as Record<string, unknown>
    if (isNativeAdt(o)) {
      const out: Record<string, unknown> = { $kind: o.kind }
      if ('value' in o) out.$value = encodeValue(o.value)
      return out
    }
    const rec: Record<string, unknown> = {}
    for (const k of Object.keys(o)) ownSet(rec, k, encodeValue(o[k]))
    return rec
  }
  return v
}

export function decodeValue(v: unknown): unknown {
  if (Array.isArray(v)) return v.map(decodeValue)
  if (v && typeof v === 'object') {
    const o = v as Record<string, unknown>
    if (typeof o.$kind === 'string') {
      const out: Record<string, unknown> = { kind: o.$kind }
      if ('$value' in o) out.value = decodeValue(o.$value)
      return out
    }
    const rec: Record<string, unknown> = {}
    for (const k of Object.keys(o)) ownSet(rec, k, decodeValue(o[k]))
    return rec
  }
  return v
}

// --- issue #1566: decode a seam value by its DECLARED type ---
//
// `Int` crosses as a JSON number and JSON.parse makes that a JS `number`, but
// the ts tier's `Int` is a `bigint`: a provider method doing `n + 1n` on it
// threw `Cannot mix BigInt and other types`, and a value past 2^53 lost digits
// before any code saw it. Nothing on the wire says which numbers are `Int`s, so
// the conversion follows the IR's declared types, which the conductor hands a
// node process in its spec (`src/revl/placement.py` `seam_typing`): each served
// or proxied key's method parameter and return types, plus the type table for
// nested record fields and variant payloads.

/** One method's declared types, as IR type strings (`Int`, `List[Pair]`). */
export interface SeamSignature {
  params: Array<string | null>
  returns: string | null
}

/** What a node process knows about the types crossing its seams. */
export interface SeamTyping {
  signatures: Record<string, Record<string, SeamSignature>>
  types: Record<string, any>
}

/** JSON.parse that keeps an integer literal past 2^53 exact, as a `bigint`
 *  (the reviver's `source` is the literal's own text, node 21+). A number
 *  within the safe range stays a `number`; `decodeAs` makes it a `bigint` when
 *  the declared type is `Int`. */
export function parseWire(text: string): any {
  return JSON.parse(text, function (this: unknown, _key: string, value: unknown,
    context?: { source?: string }) {
    if (typeof value === 'number' && !Number.isSafeInteger(value)
      && typeof context?.source === 'string' && /^-?\d+$/.test(context.source)) {
      return BigInt(context.source)
    }
    return value
  } as (this: unknown, key: string, value: unknown) => unknown)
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

function toBigInt(v: unknown): unknown {
  if (typeof v === 'bigint') return v
  if (typeof v === 'number' && Number.isInteger(v)) return BigInt(v)
  return v // not an integer: leave it for the method to refuse loudly
}

/** A wire value decoded as `type` declares: `Int` becomes a `bigint`, and the
 *  containers, records, variants and Results it can nest in are walked. A type
 *  this does not model falls back to `decodeValue`, so an undeclared shape is
 *  handled exactly as before. */
export function decodeAs(v: unknown, type: string | null | undefined,
  types: Record<string, any> = {}): unknown {
  if (type == null) return decodeValue(v)
  const { head, args } = typeHead(type)
  // issue #1619: this tier's `None` is `undefined` (the emitter's Opt checks
  // test `=== undefined`), and the wire's is JSON `null`. A declared Opt reads
  // a `null` as `None`, or a `match` takes the `Some` arm and binds `null`.
  if (head === 'Opt') return v === null || v === undefined ? undefined : decodeAs(v, args[0], types)
  if (head === 'Int') return toBigInt(v)
  if (head === 'Float') return typeof v === 'bigint' ? Number(v) : v
  if (v === null || v === undefined) return v
  if (head === 'List' && Array.isArray(v)) return v.map((x) => decodeAs(x, args[0], types))
  const tagged = typeof v === 'object' && !Array.isArray(v)
    && typeof (v as Record<string, unknown>).$kind === 'string'
    ? (v as Record<string, unknown>) : null
  if (head === 'Result' && tagged) {
    const out: Record<string, unknown> = { kind: tagged.$kind }
    const payload = tagged.$kind === 'Ok' ? args[0] : args[1]
    if ('$value' in tagged) out.value = decodeAs(tagged.$value, payload, types)
    return out
  }
  const decl = types[head]
  if (decl && typeof decl === 'object') {
    const env: Record<string, string> = {}
    ;(decl.params ?? []).forEach((p: string, i: number) => { if (args[i]) ownSet(env, p, args[i]) })
    if (decl.kind === 'record' && typeof v === 'object' && !Array.isArray(v) && !tagged) {
      const fields = (decl.fields ?? {}) as Record<string, string>
      const o = v as Record<string, unknown>
      const rec: Record<string, unknown> = {}
      for (const k of Object.keys(o)) {
        // `k in fields` is true for `k === "__proto__"` through
        // `Object.prototype`, and `fields["__proto__"]` then reads the
        // prototype OBJECT where a type name belongs. Only an OWN field name
        // declares a type.
        ownSet(rec, k, Object.hasOwn(fields, k)
          ? decodeAs(o[k], substitute(fields[k], env), types) : decodeValue(o[k]))
      }
      return rec
    }
    if (decl.kind === 'variant' && tagged) {
      const arm = (decl.cases ?? []).find((c: any) => c && c.name === tagged.$kind)
      const out: Record<string, unknown> = { kind: tagged.$kind }
      if ('$value' in tagged) {
        out.value = arm && arm.payload != null
          ? decodeAs(tagged.$value, substitute(arm.payload, env), types)
          : decodeValue(tagged.$value)
      }
      return out
    }
  }
  return decodeValue(v)
}

/** An outbound argument encoded as `type` declares, the inverse of `decodeAs`
 *  (issue #4200). A variant and a `Result` cross as `{ $kind, $value? }`, the
 *  documented wire form (docs/interop-bridge.md, "Canonical value encoding").
 *  The declared type decides, not the object's shape: a record whose fields are
 *  `kind` and `value` looks exactly like this tier's native variant, and it
 *  crosses as the record it is. Anything the types do not model only has its
 *  bigints converted. */
export function encodeAs(v: unknown, type: string | null | undefined,
  types: Record<string, any> = {}): unknown {
  if (type == null) return encodeBigInts(v)
  const { head, args } = typeHead(type)
  if (head === 'Opt') return v === null || v === undefined ? null : encodeAs(v, args[0], types)
  if (head === 'List' && Array.isArray(v)) return v.map((x) => encodeAs(x, args[0], types))
  if (!v || typeof v !== 'object' || Array.isArray(v) || v instanceof Map) return encodeBigInts(v)
  const o = v as Record<string, unknown>
  const tag = (payload: string | null | undefined): unknown => {
    const out: Record<string, unknown> = { $kind: o.kind }
    if ('value' in o) out.$value = encodeAs(o.value, payload, types)
    return out
  }
  if (head === 'Result' && isNativeAdt(o)) return tag(o.kind === 'Ok' ? args[0] : args[1])
  const decl = Object.hasOwn(types, head) ? types[head] : null
  if (!decl || typeof decl !== 'object') return encodeBigInts(v)
  const env: Record<string, string> = {}
  ;(decl.params ?? []).forEach((p: string, i: number) => { if (args[i]) ownSet(env, p, args[i]) })
  if (decl.kind === 'variant' && isNativeAdt(o)) {
    const arm = (decl.cases ?? []).find((c: any) => c && c.name === o.kind)
    return tag(arm?.payload != null ? substitute(arm.payload, env) : null)
  }
  if (decl.kind === 'record') {
    const fields = (decl.fields ?? {}) as Record<string, string>
    const rec: Record<string, unknown> = {}
    for (const k of Object.keys(o)) {
      ownSet(rec, k, encodeAs(o[k], Object.hasOwn(fields, k) ? substitute(fields[k], env) : null, types))
    }
    return rec
  }
  return encodeBigInts(v)
}

/** The declared signature of `key.method`, when the spec carried one. */
export function signatureOf(typing: SeamTyping | null | undefined, key: string,
  method: string): SeamSignature | null {
  return typing?.signatures?.[key]?.[method] ?? null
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
function clientEnv(target: SeamTarget, request: string, deadlineMs: number | null): NodeJS.ProcessEnv {
  const base: NodeJS.ProcessEnv = { ...process.env, BRIDGE_REQ: request }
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
  const body: Record<string, unknown> = {
    key, method, args: args.map((a, i) => encodeAs(a, sig?.params[i], typing?.types)),
  }
  // Absent a correlation the request line is byte-identical to the pre-118
  // wire, so an unguarded seam is untouched by this.
  if (envelope) body.correlation = envelope
  const request = JSON.stringify(body)
  let out: string
  try {
    out = execFileSync(process.execPath, ['-e', CLIENT_SRC], {
      env: clientEnv(target, request, deadlineMs),
      encoding: 'utf8',
      // Backstop the in-child deadline timer: if the child itself wedges, kill
      // it a little past the seam deadline and treat that as the same breach.
      timeout: deadlineMs != null ? Math.round(deadlineMs) + 5000 : undefined,
      maxBuffer: 64 * 1024 * 1024,
    })
  } catch (error) {
    if ((error as { code?: string }).code === 'ETIMEDOUT') {
      throw new SeamDeadlineError(key, method, deadlineMs ?? 0)
    }
    throw error
  }
  const reply = parseWire(out)
  if (reply.seamDeadline) throw new SeamDeadlineError(key, method, deadlineMs ?? 0)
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
  if (!reply.ok) throw new Error(seamFailure(reply.error, args))
  return sig ? decodeAs(reply.value, sig.returns, typing?.types) : decodeValue(reply.value)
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
    // caller's data, and erasing them would destroy the diagnostic's shape.
    for (const item of Object.values(value as Record<string, unknown>)) argNeedles(item, into)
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
    let buf = ''
    sock.on('data', async (chunk) => {
      buf += chunk
      let nl: number
      while ((nl = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, nl)
        buf = buf.slice(nl + 1)
        if (!line) continue
        let reply: unknown
        // Hoisted so the catch can scrub the failing call's own arguments out of
        // the host error text (item 421 F5). A line that fails to parse never
        // assigns it, and an empty needle set leaves the text alone.
        let callArgs: unknown[] = []
        try {
          const req = parseWire(line)
          callArgs = req.args ?? []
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
                // issue #1566: each argument decoded by its declared type,
                // so an `Int` reaches the method as a `bigint`. Without a
                // signature the arguments pass as they arrived, as before.
                const sig = signatureOf(typing, req.key, req.method)
                const args: unknown[] = sig
                  ? callArgs.map((a, i) => decodeAs(a, sig.params[i], typing?.types))
                  : callArgs
                let result = service[req.method](...args)
                if (result && typeof result.then === 'function') result = await result
                reply = { ok: true, value: encodeValue(result ?? null) }
              } finally {
                endCrossing(seq)
              }
            }
          }
        } catch (error) {
          reply = { ok: false, error: seamFailure(error, callArgs) }
        }
        sock.write(JSON.stringify(reply) + '\n')
      }
    })
    sock.on('error', () => {})
  })

  await new Promise<void>((resolve) => server.listen(socketPath, () => resolve()))
  return server
}
